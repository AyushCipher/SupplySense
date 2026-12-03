"""Generate the messy SAP-style sample extract in samples/sap_extract_messy/.

The data is synthetic (no real customer data), but the *defects* are the ones
that show up in real SAP extracts during onboarding. Each is injected on purpose
and listed in DEFECTS.md, so tests can assert the importer catches every one.

    python scripts/make_sap_sample.py
"""
from __future__ import annotations

import csv
import datetime as dt
import pathlib
import random

OUT = pathlib.Path(__file__).resolve().parents[1] / "samples" / "sap_extract_messy"
AS_OF = dt.date(2026, 12, 1)
PLANTS = ["1000", "2000", "3000"]
VENDORS = {"100001": ("Deccan Fasteners Pvt Ltd", "3", "12"),
           "100002": ("Coromandel Polymers", "2", "18"),
           "100003": ("Kaveri Electricals", "4", "15"),
           "100004": ("Godavari Packaging", "", "")}          # no expedite Z-fields
MATERIALS = [  # (matnr, description, price INR, vendor, lead time)
    ("100101", "Hex bolt M8x40 zinc", "18.50", "100001", "10"),
    ("100102", "PP granules natural 25kg", "2450.00", "100002", "12"),
    ("100103", "Cable gland PG13.5", "42.00", "100003", "9"),
    ("100104", "Corrugated box 40x30x30", "36.00", "100004", "7"),
    ("100105", "Nylon washer 8mm", "2.40", "100001", "10"),
    ("100106", "MCB 16A single pole", "310.00", "100003", "14"),
    ("100107", "Shrink film 500mm roll", "1180.00", "100004", "8"),
    ("100108", "HDPE drum 200L", "1250.00", "100002", "11"),
    ("100109", "Terminal block 4mm", "27.00", "100003", "9"),
    ("100110", "Pallet stretch wrap", "640.00", "100004", "7"),
]


def pad(m: str) -> str:
    return m.zfill(18)


def write(name: str, header: list[str], rows: list[list], delim: str = ",") -> None:
    with open(OUT / name, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=delim)
        w.writerow(header)
        w.writerows(rows)


def main() -> None:
    rng = random.Random(42)
    OUT.mkdir(parents=True, exist_ok=True)

    # ---------------- material master (zero-padded MATNR, as SAP stores it)
    mm = []
    for mat, desc, price, vendor, lt in MATERIALS:
        for plant in PLANTS:
            peinh = "100" if mat == "100107" else "1"            # price per 100 units
            p = str(round(float(price) * 100, 2)) if peinh == "100" else price
            mm.append([pad(mat), plant, desc, "EA", lt, vendor, p, peinh, "INR"])
    for r in mm:
        if r[0] == pad("100103") and r[1] == "2000":
            r[4] = ""                                            # blank PLIFZ
        if r[0] == pad("100110") and r[1] == "3000":
            r[6] = ""                                            # blank STPRS
        if r[0] == pad("100109") and r[1] == "3000":
            r[8] = "USD"                                         # currency w/o FX rate
        if r[0] == pad("100108") and r[1] == "1000":
            r[6] = "1.250,00"                                    # German decimal format
        if r[0] == pad("100105") and r[1] == "3000":
            r[5] = "100003"                                      # vendor differs by plant
    mm.append(list(next(r for r in mm if r[0] == pad("100104") and r[1] == "1000")))   # duplicate
    mm.append([pad("100101"), "4000", "Hex bolt M8x40 zinc", "EA", "10", "100001", "18.50", "1", "INR"])  # unknown plant
    write("material_master.csv",
          ["MATNR", "WERKS", "MAKTX", "MEINS", "PLIFZ", "LIFNR", "STPRS", "PEINH", "WAERS"], mm)

    # ---------------- demand history: 56 days + 14 older days that must be ignored
    rates = {}
    hist = []
    for mat, *_ in MATERIALS:
        for plant in PLANTS:
            if (mat, plant) == ("100101", "3000"):
                continue                                         # no history (new at this plant)
            rate = rng.uniform(4, 40)
            rates[(mat, plant)] = rate
            days = 20 if (mat, plant) == ("100106", "2000") else 70   # short history
            for back in range(days, 0, -1):
                d = AS_OF - dt.timedelta(days=back)
                q = max(0, round(rng.gauss(rate * (1.3 if d.weekday() >= 5 else 1.0), rate * 0.25)))
                if q:
                    qty = f"{q}-" if rng.random() < 0.1 else str(q)   # SAP trailing minus on some GI rows
                    hist.append([mat, plant, d.strftime("%Y%m%d"), qty, "EA"])
    hist.append(["100999", "1000", AS_OF.strftime("%Y%m%d"), "5", "EA"])      # orphan, outside window anyway
    hist.append(["100999", "1000", (AS_OF - dt.timedelta(days=3)).strftime("%Y%m%d"), "5", "EA"])  # orphan
    write("demand_history.csv", ["MATNR", "WERKS", "BUDAT", "MENGE", "MEINS"], hist)

    # ---------------- plant stock: semicolon-delimited, two storage locations
    st = []
    covers = [2, 5, 9, 14, 20, 30, 45, 90, 120]
    for mat, *_ in MATERIALS:
        for plant in PLANTS:
            if (mat, plant) == ("100101", "3000"):
                continue                                         # no stock record
            rate = rates.get((mat, plant), 10)
            total = int(rate * rng.choice(covers))
            main_ = int(total * 0.8)
            st.append([mat, plant, "0001", str(main_), "EA"])
            st.append([mat, plant, "0002", str(total - main_), "EA"])
    for r in st:
        if r[0] == "100102" and r[1] == "1000" and r[2] == "0002":
            r[3], r[4] = str(max(1, int(r[3]) // 10)), "KAR"     # in cartons, MARM has conversion
        if r[0] == "100105" and r[1] == "2000" and r[2] == "0002":
            r[3] = "12-"                                         # negative stock, SAP trailing minus
    st.append(list(st[0]))                                       # exact duplicate row
    st.append(["100999", "1000", "0001", "40", "EA"])            # material not in master
    write("plant_stock.csv", ["MATNR", "WERKS", "LGORT", "LABST", "MEINS"], st, delim=";")

    # ---------------- PO lines
    def day(n: int, german: bool = False) -> str:
        d = AS_OF + dt.timedelta(days=n)
        return d.strftime("%d.%m.%Y") if german else d.strftime("%Y%m%d")

    po = []
    n = 4500001000
    for i, (mat, _, _, vendor, lt) in enumerate(MATERIALS):
        for j, plant in enumerate(PLANTS):
            if rng.random() < 0.6 and (mat, plant) not in {("100110", "3000"), ("100109", "3000")}:
                n += 1
                qty = int(rates.get((mat, plant), 10) * rng.uniform(8, 20))
                due = rng.randint(2, 20)
                po.append([str(n), "00010", mat, plant, vendor, str(qty), "EA", "0",
                           day(due, german=(n % 3 == 0)), "", ""])
    # specific cases
    po.append(["4500002001", "00010", "100103", "1000", "100003", "400", "EA", "0", day(-11), "", ""])        # past due
    po.append(["4500002002", "00010", "100106", "1000", "100003", "120", "EA", "0", day(-4), day(6), ""])     # past due, confirmed later
    po.append(["4500002003", "00010", "100108", "2000", "100002", "150", "EA", "0", day(5), day(11), ""])     # supplier slip +6
    po.append(["4500002004", "00010", "100104", "3000", "100004", "900", "EA", "900", day(3), "", ""])        # fully received
    po.append(["4500002005", "00010", "100109", "1000", "100003", "300", "EA", "0", day(7), "", "X"])         # delivery complete
    po.append(["4500002006", "00010", "100101", "2000", "100001", "800", "EA", "300", day(9), "", ""])        # partially received
    po.append(["4500002006", "00010", "100101", "2000", "100001", "800", "EA", "300", day(9), "", ""])        # duplicate item
    po.append(["4500002007", "00010", "100105", "1000", "100001", "500", "EA", "0", "31.02.2026", "", ""])     # invalid date
    po.append(["4500002008", "00010", "100999", "1000", "100001", "50", "EA", "0", day(4), "", ""])           # unknown material
    po.append(["4500002009", "00010", "100108", "3000", "100002", "6", "PAK", "0", day(8), "", ""])           # unit w/o conversion
    po.append(["4500002010", "00010", "100102", "2000", "100002", "20", "KAR", "0", day(6), "", ""])          # unit with conversion
    write("po_lines.csv", ["EBELN", "EBELP", "MATNR", "WERKS", "LIFNR", "MENGE", "MEINS", "WEMNG",
                           "EINDT", "EKES_EINDT", "ELIKZ"], po)

    write("vendor_master.csv", ["LIFNR", "NAME1", "ZEXP_DAYS", "ZEXP_PREM"],
          [[v, name, d, p] for v, (name, d, p) in VENDORS.items()])
    write("uom_conversions.csv", ["MATNR", "MEINH", "UMREZ", "UMREN"],
          [["100102", "KAR", "40", "1"], ["100104", "BDL", "25", "1"]])
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
