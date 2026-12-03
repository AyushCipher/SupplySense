"""Domain model. Everything a planner sees is here; the *realized* future
(actual demand, actual PO arrival days) lives on Scenario but is never read by
detection or agents -- only by the evaluation harness."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


def node_key(sku: str, wh: str) -> str:
    return f"{sku}@{wh}"


@dataclass
class Node:
    """One SKU stocked at one warehouse."""
    sku: str
    wh: str
    on_hand: int
    forecast: list[float]       # expected daily demand, one value per horizon day
    demand_sd: float            # daily demand standard deviation (forecast error)
    unit_cost: float            # INR per unit

    @property
    def key(self) -> str:
        return node_key(self.sku, self.wh)

    @property
    def lost_margin(self) -> float:      # margin lost per unit of unmet demand
        return 0.40 * self.unit_cost

    @property
    def holding_per_day(self) -> float:  # 25% annual carrying cost
        return 0.25 * self.unit_cost / 365.0


@dataclass
class Supplier:
    supplier_id: str
    lead_time: int               # standard lead time, days
    expedite_lead_time: int      # fastest possible arrival, days
    expedite_premium: float      # extra cost as a fraction of unit cost


@dataclass
class PurchaseOrder:
    po_id: str
    sku: str
    wh: str
    qty: int
    supplier_id: str
    promised_day: int                   # day index the supplier originally promised
    revised_day: Optional[int] = None   # supplier's revised ETA signal (ASN), if any

    @property
    def key(self) -> str:
        return node_key(self.sku, self.wh)

    @property
    def expected_day(self) -> int:
        """What a planner should currently believe."""
        return self.revised_day if self.revised_day is not None else self.promised_day


@dataclass
class CostModel:
    order_fixed: float = 2000.0          # INR per new order
    transfer_per_unit_frac: float = 0.04  # transfer cost as fraction of unit cost
    transfer_lead_time: int = 2
    defer_fee_frac: float = 0.005        # reschedule fee on deferred PO value
    terminal_days: int = 30              # carrying cost charged on end-of-horizon stock
    approval_threshold: float = 50000.0  # INR; above this a human must approve


@dataclass
class Scenario:
    seed: int
    horizon: int
    nodes: dict[str, Node]
    suppliers: dict[str, Supplier]
    sku_supplier: dict[str, str]
    pos: list[PurchaseOrder]
    costs: CostModel = field(default_factory=CostModel)
    meta: dict = field(default_factory=dict)   # provenance, e.g. dataset and planning date
    # ---- hidden future: evaluation only ----
    realized_demand: dict[str, list[int]] = field(default_factory=dict, repr=False)
    realized_arrival: dict[str, int] = field(default_factory=dict, repr=False)
    shocked_nodes: set[str] = field(default_factory=set, repr=False)

    def warehouses(self) -> list[str]:
        return sorted({n.wh for n in self.nodes.values()})

    def pos_for(self, key: str) -> list[PurchaseOrder]:
        return [p for p in self.pos if p.key == key]
