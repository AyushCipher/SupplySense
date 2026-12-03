"""Synthetic but realistic scenario generator.

Important for honest evaluation: the *forecast* shown to the system and the
*realized* demand used to score it are generated separately. Realized demand
includes forecast error and unannounced demand shocks, and supplier delays are
only partially signalled (some late POs never send a revised ETA, some revised
ETAs are false alarms). So detection is a genuine prediction problem, not a
lookup of the generator's labels."""
from __future__ import annotations

import math
import random

from .models import CostModel, Node, PurchaseOrder, Scenario, Supplier, node_key

WAREHOUSES = ["BLR", "CHN", "HYD"]


def generate(seed: int, n_skus: int = 12, horizon: int = 28) -> Scenario:
    rng = random.Random(seed)
    suppliers = {
        f"SUP-{i}": Supplier(
            supplier_id=f"SUP-{i}",
            lead_time=rng.randint(7, 14),
            expedite_lead_time=rng.randint(2, 4),
            expedite_premium=round(rng.uniform(0.10, 0.25), 2),
        )
        for i in range(1, 5)
    }
    sku_supplier: dict[str, str] = {}
    nodes: dict[str, Node] = {}
    realized: dict[str, list[int]] = {}
    shocked: set[str] = set()

    for s in range(1, n_skus + 1):
        sku = f"SKU-{s:02d}"
        sku_supplier[sku] = rng.choice(list(suppliers))
        unit_cost = float(rng.choice([150, 300, 600, 1200, 2500]))
        weekly = [1.0, 0.9, 0.95, 1.0, 1.1, 1.35, 1.25]  # weekend lift
        for wh in WAREHOUSES:
            base = rng.uniform(4, 40)
            forecast = [round(base * weekly[d % 7], 2) for d in range(horizon)]
            sd = base * rng.uniform(0.15, 0.40)
            # inventory position: deliberately wide, so we get shortages AND excess
            cover_days = rng.choice([rng.uniform(1, 8), rng.uniform(8, 25),
                                     rng.uniform(25, 60), rng.uniform(70, 140)])
            on_hand = int(base * cover_days)
            node = Node(sku, wh, on_hand, forecast, round(sd, 2), unit_cost)
            nodes[node.key] = node

            # realized demand = forecast * (1 + bias) + noise, plus rare unannounced shocks
            bias = rng.gauss(0, 0.08)
            shock_day, shock_mult = None, 1.0
            if rng.random() < 0.12:
                shock_day, shock_mult = rng.randint(3, horizon - 5), rng.uniform(1.6, 2.4)
                shocked.add(node.key)
            demand = []
            for d, f in enumerate(forecast):
                mult = shock_mult if (shock_day is not None and d >= shock_day) else 1.0
                demand.append(max(0, round(rng.gauss(f * (1 + bias) * mult, sd))))
            realized[node.key] = demand

    pos: list[PurchaseOrder] = []
    realized_arrival: dict[str, int] = {}
    po_n = 0
    for key, node in nodes.items():
        if rng.random() < 0.55:
            po_n += 1
            sup = suppliers[sku_supplier[node.sku]]
            promised = rng.randint(2, min(sup.lead_time + 6, horizon - 3))
            qty = int(sum(node.forecast[:14]) * rng.uniform(0.6, 1.6))
            po = PurchaseOrder(f"PO-{seed}-{po_n:03d}", node.sku, node.wh, qty,
                               sup.supplier_id, promised)
            truly_late = rng.random() < 0.25
            if truly_late:
                actual = promised + rng.randint(4, 10)
                if rng.random() < 0.8:            # most late suppliers send an ASN...
                    po.revised_day = actual + rng.choice([-1, 0, 0, 1])
            else:
                actual = promised + rng.choice([0, 0, 0, 1])
                if rng.random() < 0.06:           # ...and some ASNs are false alarms
                    po.revised_day = promised + rng.randint(3, 6)
            realized_arrival[po.po_id] = actual
            pos.append(po)

    return Scenario(seed=seed, horizon=horizon, nodes=nodes, suppliers=suppliers,
                    sku_supplier=sku_supplier, pos=pos, costs=CostModel(),
                    realized_demand=realized, realized_arrival=realized_arrival,
                    shocked_nodes=shocked)
