"""Per-customer onboarding configuration. Everything that differs between SAP
installations (plant codes, file names, column names, Z-fields, FX, defaults)
lives here, so onboarding a new customer is a config change, not a code change."""
from __future__ import annotations

import json
import pathlib
from dataclasses import asdict, dataclass, field

# SAP field -> meaning. Standard SAP table/field names; Z-fields are customer custom fields.
DEFAULT_COLUMNS = {
    "material_master": {   # MARA + MARC + MBEW, one row per material x plant
        "MATNR": "material", "WERKS": "plant", "MAKTX": "description", "MEINS": "base_uom",
        "PLIFZ": "lead_time_days", "LIFNR": "vendor", "STPRS": "std_price",
        "PEINH": "price_unit", "WAERS": "currency",
    },
    "plant_stock": {       # MARD, one row per material x plant x storage location
        "MATNR": "material", "WERKS": "plant", "LGORT": "storage_loc", "LABST": "unrestricted_qty",
        "MEINS": "uom",
    },
    "po_lines": {          # EKPO + EKET (+ EKES confirmation), one row per PO item schedule line
        "EBELN": "po", "EBELP": "item", "MATNR": "material", "WERKS": "plant", "LIFNR": "vendor",
        "MENGE": "qty", "MEINS": "uom", "WEMNG": "received_qty", "EINDT": "delivery_date",
        "EKES_EINDT": "confirmed_date", "ELIKZ": "delivery_complete",
    },
    "vendor_master": {     # LFA1 + customer Z-fields for expedite terms
        "LIFNR": "vendor", "NAME1": "name", "ZEXP_DAYS": "expedite_lead_days",
        "ZEXP_PREM": "expedite_premium_pct",
    },
    "uom_conversions": {   # MARM: 1 MEINH = UMREZ/UMREN base units
        "MATNR": "material", "MEINH": "alt_uom", "UMREZ": "numerator", "UMREN": "denominator",
    },
    "demand_history": {    # goods issues to customers (movement type 601) or sales history
        "MATNR": "material", "WERKS": "plant", "BUDAT": "date", "MENGE": "qty", "MEINS": "uom",
    },
}

DEFAULT_FILES = {t: f"{t}.csv" for t in DEFAULT_COLUMNS}


@dataclass
class ErpConfig:
    as_of: str                                   # planning date, ISO (YYYY-MM-DD)
    plants: dict[str, str] = field(default_factory=lambda: {"1000": "BLR", "2000": "CHN", "3000": "HYD"})
    fx_to_inr: dict[str, float] = field(default_factory=lambda: {"INR": 1.0})
    horizon: int = 28
    history_days: int = 56
    # Assumptions used when the extract does not say. Each use is logged as a WARNING.
    default_lead_time_days: int = 14
    default_expedite_days: int = 3
    default_expedite_premium: float = 0.15
    past_due_assume_days: int = 3                # an overdue open PO is assumed to arrive this many days out
    files: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_FILES))
    columns: dict[str, dict[str, str]] = field(default_factory=lambda: json.loads(json.dumps(DEFAULT_COLUMNS)))

    @classmethod
    def load(cls, path: str | pathlib.Path) -> "ErpConfig":
        return cls(**json.loads(pathlib.Path(path).read_text()))

    def to_dict(self) -> dict:
        return asdict(self)
