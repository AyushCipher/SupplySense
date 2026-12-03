"""Import SAP-style CSV extracts into a Scenario, recording every data problem.

Rules of thumb used throughout:
  * A row that cannot be planned on safely (no price, unknown plant, unparseable
    date, quantity in a unit we cannot convert) is dropped and logged as ERROR.
  * A row with a fixable or assumable problem is loaded and logged as WARNING,
    with the fix or assumption stated in the message.
  * Nothing is silently changed.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import pathlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from statistics import median

from ..forecast import weekday_forecast
from ..models import CostModel, Node, PurchaseOrder, Scenario, Supplier, node_key
from .config import ErpConfig
from .report import ERROR, INFO, WARNING, QualityReport

REQUIRED_FILES = ("material_master", "plant_stock", "po_lines")
# Required *internal* fields per extract; the customer's column names come from config.
REQUIRED_FIELDS = {
    "material_master": ("material", "plant", "std_price"),
    "plant_stock": ("material", "plant", "unrestricted_qty"),
    "po_lines": ("po", "material", "plant", "qty", "delivery_date"),
    "vendor_master": ("vendor",),
    "uom_conversions": ("material", "alt_uom", "numerator", "denominator"),
    "demand_history": ("material", "plant", "date", "qty"),
}
UNKNOWN_VENDOR = "VENDOR-UNKNOWN"


@dataclass
class ImportResult:
    scenario: Scenario | None
    report: QualityReport
    descriptions: dict[str, str] = field(default_factory=dict)   # material -> MAKTX


# ---------------------------------------------------------------- parsing helpers
def parse_number(s: str) -> float:
    """Handles 1234.5, 1,234.5, German 1.234,5, and SAP trailing minus (12-)."""
    s = s.strip().replace(" ", "")
    if not s:
        raise ValueError("blank")
    neg = s.endswith("-")
    if neg:
        s = s[:-1]
    if "," in s and ("." not in s or s.rfind(",") > s.rfind(".")):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    v = float(s)
    return -v if neg else v


def parse_date(s: str) -> dt.date | None:
    """SAP exports dates as YYYYMMDD, DD.MM.YYYY or ISO; 00000000 means empty."""
    s = s.strip()
    if not s or set(s) <= {"0", ".", "-"}:
        return None
    for fmt in ("%Y%m%d", "%d.%m.%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unrecognised date {s!r}")


def norm_matnr(s: str) -> str:
    """SAP ALPHA conversion: numeric material numbers are stored zero-padded to 18
    characters but often exported without padding. Normalise by stripping zeros."""
    s = s.strip()
    return (s.lstrip("0") or "0") if s.isdigit() else s.upper()


def _read(text: str) -> tuple[list[str], list[tuple[int, dict]]]:
    first = text.splitlines()[0] if text.strip() else ""
    delim = ";" if first.count(";") > first.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    header = [h.strip() for h in (reader.fieldnames or [])]
    reader.fieldnames = header
    rows = [(i + 2, {k: (v or "").strip() for k, v in r.items() if k is not None})
            for i, r in enumerate(reader)]
    return header, rows


# ---------------------------------------------------------------- importer
class _Importer:
    def __init__(self, sources: dict[str, str], cfg: ErpConfig):
        self.src, self.cfg = sources, cfg
        self.rep = QualityReport()
        self.as_of = dt.date.fromisoformat(cfg.as_of)

    def table(self, name: str) -> list[tuple[int, dict]]:
        """Rows of one extract, columns renamed from SAP names to internal names."""
        fname = self.cfg.files[name]
        if name not in self.src:
            sev = ERROR if name in REQUIRED_FILES else WARNING
            self.rep.add("missing_file", sev, fname, None, name, "file not provided")
            self.rep.rows_in[name] = 0
            return []
        header, rows = _read(self.src[name])
        self.rep.rows_in[name] = len(rows)
        cols = self.cfg.columns[name]
        missing_required = False
        for col, internal in cols.items():
            if col not in header:
                req = internal in REQUIRED_FIELDS[name]
                missing_required |= req
                self.rep.add("missing_column", ERROR if req else WARNING, fname, None, col,
                             f"column {col} ({internal}) not in header")
        unmapped = [f for f in REQUIRED_FIELDS[name] if f not in cols.values()]
        for internal in unmapped:
            self.rep.add("missing_column", ERROR, fname, None, internal, f"no column mapped to {internal}")
        if missing_required or unmapped:
            return []
        out, padded = [], 0
        for line, r in rows:
            m = {cols[k]: r.get(k, "") for k in cols}
            if "material" in m and m["material"]:
                raw = m["material"]
                m["material"] = norm_matnr(raw)
                padded += raw != m["material"] and raw.isdigit()
            out.append((line, m))
        if padded:
            self.rep.add("leading_zeros", INFO, fname, None, "MATNR",
                         f"{padded} material numbers had leading zeros stripped")
        return out

    def num(self, val: str, file: str, line: int, key: str, fld: str, required: bool = True) -> float | None:
        if not val:
            if required:
                self.rep.add("missing_field", ERROR, file, line, key, f"{fld} is blank; row dropped")
            return None
        try:
            return parse_number(val)
        except ValueError:
            self.rep.add("bad_number", ERROR, file, line, key, f"{fld}={val!r} is not a number; row dropped")
            return None

    def to_base(self, qty: float, uom: str, material: str, file: str, line: int, key: str) -> float | None:
        base = self.base_uom.get(material, "")
        uom = uom.upper()
        if not uom or not base or uom == base:
            return qty
        f = self.conv.get((material, uom))
        if f is None:
            self.rep.add("unit_mismatch", ERROR, file, line, key,
                         f"quantity in {uom}, base unit is {base}, no MARM conversion; row dropped")
            return None
        self.rep.add("unit_converted", INFO, file, line, key, f"{qty:g} {uom} -> {qty * f:g} {base}")
        return qty * f

    # ------------------------------------------------------------ steps
    def run(self) -> ImportResult:
        cfg, rep = self.cfg, self.rep
        F = cfg.files

        # UoM conversions (MARM)
        self.conv: dict[tuple[str, str], float] = {}
        n = 0
        for line, r in self.table("uom_conversions"):
            key = f"{r['material']}/{r['alt_uom']}"
            num = self.num(r["numerator"], F["uom_conversions"], line, key, "UMREZ")
            den = self.num(r["denominator"], F["uom_conversions"], line, key, "UMREN")
            if num is None or den is None or den == 0:
                continue
            self.conv[(r["material"], r["alt_uom"].upper())] = num / den
            n += 1
        rep.rows_loaded["uom_conversions"] = n

        # Vendors (LFA1 + Z-fields)
        vendors: dict[str, dict] = {}
        for line, r in self.table("vendor_master"):
            v = r["vendor"]
            if v in vendors:
                rep.add("duplicate_key", WARNING, F["vendor_master"], line, v, "duplicate vendor; first row kept")
                continue
            vendors[v] = {"name": r.get("name", ""),
                          "exp_days": self.num(r.get("expedite_lead_days", ""), F["vendor_master"], line, v,
                                               "ZEXP_DAYS", required=False),
                          "exp_prem": self.num(r.get("expedite_premium_pct", ""), F["vendor_master"], line, v,
                                               "ZEXP_PREM", required=False)}
        rep.rows_loaded["vendor_master"] = len(vendors)

        # Material master (MARA/MARC/MBEW)
        mm: dict[tuple[str, str], dict] = {}
        self.base_uom: dict[str, str] = {}
        desc: dict[str, str] = {}
        f = F["material_master"]
        for line, r in self.table("material_master"):
            mat, plant = r["material"], r["plant"]
            key = f"{mat}@{plant}"
            if not mat or not plant:
                rep.add("missing_field", ERROR, f, line, key, "MATNR or WERKS blank; row dropped")
                continue
            if plant not in cfg.plants:
                rep.add("unknown_plant", ERROR, f, line, key, f"plant {plant} not in plant map; row dropped")
                continue
            if (mat, plant) in mm:
                rep.add("duplicate_key", WARNING, f, line, key, "duplicate material x plant; first row kept")
                continue
            price = self.num(r["std_price"], f, line, key, "STPRS")
            if price is None:
                continue
            cur = (r.get("currency") or "INR").upper()
            if cur not in cfg.fx_to_inr:
                rep.add("unknown_currency", ERROR, f, line, key, f"currency {cur} has no FX rate; row dropped")
                continue
            per = self.num(r.get("price_unit", ""), f, line, key, "PEINH", required=False) or 1.0
            if per > 1:
                rep.add("price_unit", INFO, f, line, key, f"STPRS {price:g} per {per:g} units -> {price / per:g} per unit")
            lt = self.num(r.get("lead_time_days", ""), f, line, key, "PLIFZ", required=False)
            if lt is None:
                lt = cfg.default_lead_time_days
                rep.add("default_used", WARNING, f, line, key, f"PLIFZ blank; lead time {lt} days assumed")
            vendor = r.get("vendor") or ""
            if not vendor:
                vendor = UNKNOWN_VENDOR
                rep.add("default_used", WARNING, f, line, key, f"LIFNR blank; assigned to {UNKNOWN_VENDOR}")
            uom = (r.get("base_uom") or "EA").upper()
            if self.base_uom.setdefault(mat, uom) != uom:
                rep.add("unit_mismatch", WARNING, f, line, key,
                        f"base unit {uom} differs from {self.base_uom[mat]} at another plant; {self.base_uom[mat]} used")
            desc.setdefault(mat, r.get("description", ""))
            mm[(mat, plant)] = {"cost": price / per * cfg.fx_to_inr[cur], "lt": int(round(lt)), "vendor": vendor}
        rep.rows_loaded["material_master"] = len(mm)

        # Plant stock (MARD), summed over storage locations
        stock: dict[tuple[str, str], float] = defaultdict(float)
        seen: set = set()
        f, n = F["plant_stock"], 0
        for line, r in self.table("plant_stock"):
            mat, plant, sloc = r["material"], r["plant"], r.get("storage_loc", "")
            key = f"{mat}@{plant}/{sloc}"
            if plant not in cfg.plants:
                rep.add("unknown_plant", ERROR, f, line, key, f"plant {plant} not in plant map; row dropped")
                continue
            if (mat, plant) not in mm:
                rep.add("orphan_material", ERROR, f, line, key, "no usable material-master record (missing, or dropped above); row dropped")
                continue
            if (mat, plant, sloc) in seen:
                rep.add("duplicate_key", WARNING, f, line, key, "duplicate material x plant x storage location; first row kept")
                continue
            q = self.num(r["unrestricted_qty"], f, line, key, "LABST")
            if q is None:
                continue
            q = self.to_base(q, r.get("uom", ""), mat, f, line, key)
            if q is None:
                continue
            if q < 0:
                rep.add("negative_stock", WARNING, f, line, key, f"LABST {q:g} < 0; treated as 0")
                q = 0.0
            seen.add((mat, plant, sloc))
            stock[(mat, plant)] += q
            n += 1
        rep.rows_loaded["plant_stock"] = n
        for (mat, plant) in mm:
            if (mat, plant) not in stock:
                rep.add("missing_field", WARNING, f, None, f"{mat}@{plant}", "no stock record; on-hand 0 assumed")

        # Purchase order lines (EKPO/EKET/EKES)
        pos: list[PurchaseOrder] = []
        seen = set()
        f = F["po_lines"]
        for line, r in self.table("po_lines"):
            mat, plant = r["material"], r["plant"]
            key = f"{r['po']}/{r.get('item', '')}"
            if not r["po"]:
                rep.add("missing_field", ERROR, f, line, key, "EBELN blank; row dropped")
                continue
            if (r["po"], r.get("item", "")) in seen:
                rep.add("duplicate_key", WARNING, f, line, key, "duplicate PO item; first row kept")
                continue
            if plant not in cfg.plants:
                rep.add("unknown_plant", ERROR, f, line, key, f"plant {plant} not in plant map; row dropped")
                continue
            if (mat, plant) not in mm:
                rep.add("orphan_material", ERROR, f, line, key, f"material {mat} at {plant} has no usable material-master record; row dropped")
                continue
            if r.get("delivery_complete", "").upper() == "X":
                rep.add("po_closed", INFO, f, line, key, "ELIKZ=X (delivery complete); skipped")
                seen.add((r["po"], r.get("item", "")))
                continue
            qty = self.num(r["qty"], f, line, key, "MENGE")
            if qty is None:
                continue
            got = self.num(r.get("received_qty", ""), f, line, key, "WEMNG", required=False) or 0.0
            open_qty = qty - got
            if open_qty <= 0:
                rep.add("po_closed", INFO, f, line, key, f"fully received ({got:g} of {qty:g}); skipped")
                seen.add((r["po"], r.get("item", "")))
                continue
            open_qty = self.to_base(open_qty, r.get("uom", ""), mat, f, line, key)
            if open_qty is None:
                continue
            try:
                due = parse_date(r["delivery_date"])
                conf = parse_date(r.get("confirmed_date", ""))
            except ValueError as e:
                rep.add("bad_date", ERROR, f, line, key, f"{e}; row dropped")
                continue
            if due is None:
                rep.add("missing_field", ERROR, f, line, key, "EINDT blank; row dropped")
                continue
            promised = (due - self.as_of).days
            revised = (conf - self.as_of).days if conf and conf != due else None
            if promised < 0 and (revised is None or revised < 0):
                revised = cfg.past_due_assume_days
                rep.add("po_past_due", WARNING, f, line, key,
                        f"due {due.isoformat()}, {-promised} days overdue, not received; "
                        f"assumed to arrive in {revised} days")
            vendor = r.get("vendor") or mm[(mat, plant)]["vendor"]
            seen.add((r["po"], r.get("item", "")))
            pos.append(PurchaseOrder(f"{r['po']}/{r.get('item', '')}".rstrip("/"), mat, cfg.plants[plant],
                                     int(round(open_qty)), vendor, promised, revised))
        rep.rows_loaded["po_lines"] = len(pos)

        # Demand history -> forecast
        start = self.as_of - dt.timedelta(days=cfg.history_days)
        hist: dict[tuple[str, str], dict[dt.date, float]] = defaultdict(lambda: defaultdict(float))
        f, n = F["demand_history"], 0
        orphans: dict[str, list[int]] = defaultdict(list)   # one issue per node, not per row
        for line, r in self.table("demand_history"):
            mat, plant = r["material"], r["plant"]
            key = f"{mat}@{plant}"
            if plant not in cfg.plants or (mat, plant) not in mm:
                orphans[key].append(line)
                continue
            try:
                d = parse_date(r["date"])
            except ValueError as e:
                rep.add("bad_date", ERROR, f, line, key, f"{e}; row dropped")
                continue
            if d is None or not (start <= d < self.as_of):
                continue          # outside the history window: ignored, not an error
            q = self.num(r["qty"], f, line, key, "MENGE")
            if q is None:
                continue
            q = self.to_base(abs(q), r.get("uom", ""), mat, f, line, key)
            if q is None:
                continue
            hist[(mat, plant)][d] += q
            n += 1
        for key, lines in orphans.items():
            rep.add("orphan_material", ERROR, f, lines[0], key,
                    f"{len(lines)} history rows with no usable material-master record; dropped")
        rep.rows_loaded["demand_history"] = n

        # Suppliers and nodes
        vendor_lts: dict[str, list[int]] = defaultdict(list)
        mat_vendors: dict[str, Counter] = defaultdict(Counter)
        for (mat, plant), m in mm.items():
            vendor_lts[m["vendor"]].append(m["lt"])
            mat_vendors[mat][m["vendor"]] += 1
        for p in pos:
            vendor_lts.setdefault(p.supplier_id, [cfg.default_lead_time_days])
        suppliers = {}
        for v, lts in sorted(vendor_lts.items()):
            vm = vendors.get(v, {})
            ed, ep = vm.get("exp_days"), vm.get("exp_prem")
            if ed is None or ep is None:
                rep.add("default_used", WARNING, F["vendor_master"], None, v,
                        f"no expedite terms; assumed {cfg.default_expedite_days} days at "
                        f"{cfg.default_expedite_premium:.0%} premium")
            suppliers[v] = Supplier(v, int(median(lts)),
                                    int(ed) if ed is not None else cfg.default_expedite_days,
                                    ep / 100 if ep is not None else cfg.default_expedite_premium)
        sku_supplier = {}
        for mat, cnt in mat_vendors.items():
            sku_supplier[mat] = cnt.most_common(1)[0][0]
            if len(cnt) > 1:
                rep.add("vendor_conflict", WARNING, F["material_master"], None, mat,
                        f"fixed vendors {dict(cnt)}; {sku_supplier[mat]} used for planning")

        nodes = {}
        first_wd = self.as_of.weekday()
        for (mat, plant), m in sorted(mm.items()):
            h = hist.get((mat, plant), {})
            if not h:
                rep.add("no_history", WARNING, F["demand_history"], None, f"{mat}@{plant}",
                        "no demand history in window; zero forecast")
                fc, sd = [0.0] * cfg.horizon, 0.0
            else:
                first = min(h)
                if (first - start).days > 7:
                    rep.add("short_history", WARNING, F["demand_history"], None, f"{mat}@{plant}",
                            f"history starts {first.isoformat()}, {(self.as_of - first).days} of "
                            f"{cfg.history_days} days")
                series = [h.get(first + dt.timedelta(days=i), 0.0) for i in range((self.as_of - first).days)]
                fc, sd = weekday_forecast(series, cfg.horizon, first_wd)
            wh = cfg.plants[plant]
            nodes[node_key(mat, wh)] = Node(mat, wh, int(round(stock.get((mat, plant), 0.0))), fc, sd,
                                            round(m["cost"], 2))

        if any(i.severity == ERROR and i.check == "missing_file" for i in rep.issues) or not nodes:
            return ImportResult(None, rep, desc)
        scn = Scenario(seed=0, horizon=cfg.horizon, nodes=nodes, suppliers=suppliers,
                       sku_supplier=sku_supplier, pos=pos, costs=CostModel())
        return ImportResult(scn, rep, desc)


def import_extracts(source: str | pathlib.Path | dict[str, str], cfg: ErpConfig) -> ImportResult:
    """source: a folder containing the extract files, or {table_name: csv_text}."""
    if isinstance(source, dict):
        texts = source
    else:
        folder = pathlib.Path(source)
        texts = {}
        for t, fname in cfg.files.items():
            p = folder / fname
            if p.exists():
                texts[t] = p.read_text(encoding="utf-8-sig")
    return _Importer(texts, cfg).run()
