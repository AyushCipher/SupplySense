"""Scenarios with REAL demand from the M5 (Walmart) dataset.

What is real:  daily unit sales per item per store (M5, stores CA_1..CA_3 used as
               three stocking locations), and item sell prices.
What is NOT:   on-hand stock, purchase orders, suppliers, lead times, ETA
               revisions and cost parameters. These are generated with the same
               rules as data_gen.py, because M5 has no supply-side data.

The forecast is fitted only on the 56 days before the planning date; the system
is scored on the actual sales of the next 28 days, which it never sees.

Data: M5 Forecasting competition (Makridakis et al., 2022; Walmart via Kaggle),
fetched from Nixtla's public mirror by scripts/fetch_m5.py. Not redistributed here.

Caveat: M5 records sales, not demand. Days where a store was out of stock show
low sales, so realized "demand" is censored. See README limitations.
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import json
import pathlib
import random
import zipfile
from statistics import mean

from .forecast import weekday_forecast
from .models import CostModel, Node, PurchaseOrder, Scenario, Supplier

ROOT = pathlib.Path(__file__).resolve().parents[1]
RAW_ZIP = ROOT / "data" / "raw" / "m5" / "m5.zip"
PANEL = ROOT / "data" / "raw" / "m5" / "panel_ca123.json.gz"
STORES = {"CA_1": "STORE-1", "CA_2": "STORE-2", "CA_3": "STORE-3"}
KEEP_DAYS = 730
MIN_MEAN = 2.0              # units/day in EVERY store over the kept window
HISTORY, HORIZON = 56, 28
COST_FRACTION = 0.6         # ASSUMPTION: unit cost = 60% of sell price (40% gross margin)
USD_TO_INR = 83.0           # ASSUMPTION: fixed rate, so M5 (USD) uses the same INR cost model as the
                            # synthetic data (fixed order cost, approval threshold). Without it a USD 3
                            # item would pay an INR 2,000 order cost and the comparison is meaningless.


def build_panel(zip_path: pathlib.Path = RAW_ZIP, out: pathlib.Path = PANEL) -> dict:
    """One pass over the M5 zip -> compact panel of eligible items (gzip JSON)."""
    z = zipfile.ZipFile(zip_path)
    with z.open("calendar.csv") as f:
        cal = list(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")))
    sales: dict[str, dict[str, list[int]]] = {}
    with z.open("sales_train_evaluation.csv") as f:
        r = csv.reader(io.TextIOWrapper(f, encoding="utf-8"))
        header = next(r)
        first_d = header.index("d_1")
        n_days = len(header) - first_d
        for row in r:
            item, store = row[0], row[3]
            if store in STORES:
                sales.setdefault(item, {})[store] = [int(x) for x in row[-KEEP_DAYS:]]
    start = n_days - KEEP_DAYS
    dates = [cal[start + i]["date"] for i in range(KEEP_DAYS)]
    weeks = [cal[start + i]["wm_yr_wk"] for i in range(KEEP_DAYS)]
    items = {it: s for it, s in sales.items()
             if len(s) == len(STORES) and all(mean(v) >= MIN_MEAN for v in s.values())}
    prices: dict[str, dict[str, float]] = {}
    week_set = set(weeks)
    with z.open("sell_prices.csv") as f:
        for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
            if row["store_id"] in STORES and row["item_id"] in items and row["wm_yr_wk"] in week_set:
                prices.setdefault(row["item_id"], {}).setdefault(row["wm_yr_wk"], [])
                prices[row["item_id"]][row["wm_yr_wk"]].append(float(row["sell_price"]))
    price = {it: {w: round(mean(v), 2) for w, v in wk.items()} for it, wk in prices.items()}
    panel = {"source": "M5 sales_train_evaluation.csv + sell_prices.csv (Nixtla mirror)",
             "stores": STORES, "dates": dates, "weeks": weeks, "min_mean": MIN_MEAN,
             "items": {it: {"sales": s, "price": price.get(it, {})} for it, s in sorted(items.items())
                       if price.get(it)}}
    out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out, "wt", encoding="utf-8") as f:
        json.dump(panel, f)
    return panel


_cache: dict[str, dict] = {}


def load_panel(path: pathlib.Path = PANEL) -> dict:
    key = str(path)
    if key not in _cache:
        if not path.exists():
            raise FileNotFoundError(f"{path} missing. Run: python scripts/fetch_m5.py")
        with gzip.open(path, "rt", encoding="utf-8") as f:
            _cache[key] = json.load(f)
    return _cache[key]


def m5_scenario(seed: int, panel: dict | None = None, n_skus: int = 12) -> Scenario:
    """Real demand + synthetic supply side. Deterministic in `seed`."""
    panel = panel or load_panel()
    rng = random.Random(seed)
    n_days = len(panel["dates"])
    origin = rng.randint(HISTORY, n_days - HORIZON)          # first planning day index
    first_wd = dt.date.fromisoformat(panel["dates"][origin]).weekday()
    items = rng.sample(sorted(panel["items"]), n_skus)

    suppliers = {f"SUP-{i}": Supplier(f"SUP-{i}", rng.randint(7, 14), rng.randint(2, 4),
                                      round(rng.uniform(0.10, 0.25), 2)) for i in range(1, 5)}
    nodes, realized, sku_supplier = {}, {}, {}
    for item in items:
        rec = panel["items"][item]
        sku_supplier[item] = rng.choice(list(suppliers))
        wk = panel["weeks"][origin]
        price = rec["price"].get(wk) or mean(rec["price"].values())
        unit_cost = round(price * COST_FRACTION * USD_TO_INR, 2)
        for store, wh in panel["stores"].items():
            hist = rec["sales"][store][origin - HISTORY:origin]
            fc, sd = weekday_forecast(hist, HORIZON, first_wd)
            base = max(mean(fc), 0.1)
            cover = rng.choice([rng.uniform(1, 8), rng.uniform(8, 25), rng.uniform(25, 60), rng.uniform(70, 140)])
            node = Node(item, wh, int(base * cover), fc, max(sd, 0.1), unit_cost)
            nodes[node.key] = node
            realized[node.key] = rec["sales"][store][origin:origin + HORIZON]

    pos, arrival, n = [], {}, 0
    for key, node in nodes.items():
        if rng.random() < 0.55:
            n += 1
            sup = suppliers[sku_supplier[node.sku]]
            promised = rng.randint(2, min(sup.lead_time + 6, HORIZON - 3))
            qty = max(1, int(sum(node.forecast[:14]) * rng.uniform(0.6, 1.6)))
            po = PurchaseOrder(f"PO-M5-{seed}-{n:03d}", node.sku, node.wh, qty, sup.supplier_id, promised)
            if rng.random() < 0.25:
                actual = promised + rng.randint(4, 10)
                if rng.random() < 0.8:
                    po.revised_day = actual + rng.choice([-1, 0, 0, 1])
            else:
                actual = promised + rng.choice([0, 0, 0, 1])
                if rng.random() < 0.06:
                    po.revised_day = promised + rng.randint(3, 6)
            arrival[po.po_id] = actual
            pos.append(po)

    scn = Scenario(seed=seed, horizon=HORIZON, nodes=nodes, suppliers=suppliers, sku_supplier=sku_supplier,
                   pos=pos, costs=CostModel(), realized_demand=realized, realized_arrival=arrival)
    scn.meta = {"dataset": "M5", "origin_date": panel["dates"][origin], "items": items,
                "assumptions": {"cost_fraction_of_price": COST_FRACTION, "usd_to_inr": USD_TO_INR}}
    return scn
