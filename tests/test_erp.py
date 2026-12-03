import pathlib

import pytest

from supplysense.detect import LATE_PO, detect
from supplysense.erp import ErpConfig, import_extracts
from supplysense.erp.importer import norm_matnr, parse_date, parse_number
from supplysense.forecast import weekday_forecast
from supplysense.pipeline import PlanRun

SAMPLE = pathlib.Path(__file__).resolve().parents[1] / "samples" / "sap_extract_messy"


@pytest.fixture(scope="module")
def messy():
    return import_extracts(SAMPLE, ErpConfig.load(SAMPLE / "onboarding.json"))


def test_sap_number_date_and_material_formats():
    assert parse_number("1.250,00") == 1250.0          # German decimal
    assert parse_number("1,250.00") == 1250.0
    assert parse_number("12-") == -12.0                # SAP trailing minus
    assert parse_date("20261201").isoformat() == "2026-12-01"
    assert parse_date("01.12.2026").isoformat() == "2026-12-01"
    assert parse_date("00000000") is None              # SAP empty date
    with pytest.raises(ValueError):
        parse_date("31.02.2026")
    assert norm_matnr("000000000000100101") == "100101"
    assert norm_matnr("ab-12") == "AB-12"


def test_every_injected_defect_is_reported(messy):
    """samples/sap_extract_messy/DEFECTS.md lists each injected defect; the report
    must find exactly those, no more and no fewer."""
    assert messy.report.counts() == {
        "leading_zeros": 1, "default_used": 2, "price_unit": 3, "unknown_currency": 1,
        "missing_field": 2, "duplicate_key": 3, "unknown_plant": 1, "unit_converted": 2,
        "negative_stock": 1, "orphan_material": 9, "po_past_due": 1, "po_closed": 2,
        "bad_date": 1, "unit_mismatch": 1, "vendor_conflict": 1, "no_history": 1,
        "short_history": 1,
    }
    md = messy.report.to_markdown()
    assert "unknown_currency" in md and "po_past_due" in md


def test_mapped_values(messy):
    scn = messy.scenario
    assert scn.nodes["100107@BLR"].unit_cost == 1180.0     # STPRS per PEINH=100 divided
    assert scn.nodes["100108@BLR"].unit_cost == 1250.0     # German decimal parsed
    assert "100109@HYD" not in scn.nodes                   # USD row dropped, no FX rate
    assert "100110@HYD" not in scn.nodes                   # blank price dropped
    assert scn.nodes["100101@HYD"].on_hand == 0            # no stock record
    pos = {p.po_id: p for p in scn.pos}
    assert pos["4500002010/00010"].qty == 800              # 20 KAR x 40 (MARM)
    assert "4500002009/00010" not in pos                   # PAK without conversion
    assert pos["4500002006/00010"].qty == 500              # 800 ordered - 300 received
    assert "4500002004/00010" not in pos and "4500002005/00010" not in pos   # closed
    assert pos["4500002001/00010"].promised_day == -11 and pos["4500002001/00010"].revised_day == 3
    assert pos["4500002002/00010"].revised_day == 6         # vendor confirmation wins
    assert pos["4500002003/00010"].revised_day - pos["4500002003/00010"].promised_day == 6
    assert scn.sku_supplier["100105"] == "100001"          # majority vendor on conflict
    assert scn.suppliers["100004"].expedite_lead_time == 3  # default: no Z-fields
    assert scn.suppliers["100002"].expedite_premium == 0.18


def test_stock_sums_storage_locations_and_clamps_negative():
    cfg = ErpConfig(as_of="2026-12-01")
    src = {
        "material_master": "MATNR,WERKS,STPRS,PLIFZ,LIFNR\n0000100,1000,10,7,V1\n",
        "plant_stock": "MATNR;WERKS;LGORT;LABST\n100;1000;0001;30\n100;1000;0002;12\n100;1000;0003;5-\n",
        "po_lines": "EBELN,EBELP,MATNR,WERKS,MENGE,EINDT\n",
    }
    res = import_extracts(src, cfg)
    assert res.scenario.nodes["100@BLR"].on_hand == 42
    assert res.report.counts()["negative_stock"] == 1


def test_missing_required_file_blocks_import():
    res = import_extracts({"material_master": "MATNR,WERKS,STPRS\n1,1000,5\n"}, ErpConfig(as_of="2026-12-01"))
    assert res.scenario is None
    assert {i.check for i in res.report.issues if i.severity == "ERROR"} == {"missing_file"}


def test_new_customer_is_a_config_change_not_a_code_change():
    """A customer whose extract uses different headers and plant codes onboards via config."""
    cfg = ErpConfig(as_of="2026-12-01", plants={"IN01": "PUNE"})
    cfg.columns["material_master"] = {"Material": "material", "Plant": "plant", "Price": "std_price",
                                      "LeadTime": "lead_time_days", "Vendor": "vendor"}
    cfg.columns["plant_stock"] = {"Material": "material", "Plant": "plant", "Qty": "unrestricted_qty"}
    cfg.columns["po_lines"] = {"PO": "po", "Material": "material", "Plant": "plant",
                               "Qty": "qty", "Due": "delivery_date"}
    res = import_extracts({
        "material_master": "Material,Plant,Price,LeadTime,Vendor\nA1,IN01,100,5,V9\n",
        "plant_stock": "Material,Plant,Qty\nA1,IN01,70\n",
        "po_lines": "PO,Material,Plant,Qty,Due\n77,A1,IN01,40,2026-12-04\n",
    }, cfg)
    assert not [i for i in res.report.issues if i.check == "missing_column"]
    assert res.scenario.nodes["A1@PUNE"].on_hand == 70
    assert res.scenario.pos[0].promised_day == 3


def test_imported_scenario_runs_through_the_governed_pipeline(messy):
    run = PlanRun(messy.scenario, use_llm=False).run()
    s = run.summary()
    assert s["audit_ok"] and s["proposals"] > 0
    late = {e.detail["po_id"] for e in detect(messy.scenario) if e.kind == LATE_PO}
    assert {"4500002001/00010", "4500002002/00010", "4500002003/00010"} <= late


def test_weekday_forecast_uses_history_only():
    hist = [10.0, 10, 10, 10, 10, 20, 20] * 8          # Mon..Sun, weekend doubles
    fc, sd = weekday_forecast(hist, 7, first_weekday=0)
    assert fc[5] > fc[0] * 1.8 and sd < 0.01
    assert weekday_forecast([], 3, 0) == ([0.0, 0.0, 0.0], 0.0)


def test_import_api_sample_and_upload():
    from fastapi.testclient import TestClient
    from supplysense.api import app
    c = TestClient(app)
    r = c.post("/api/import/sample")
    assert r.status_code == 200
    assert r.json()["data_quality"]["by_severity"]["ERROR"] == 14
    assert c.get("/api/import/report").json()["source"].startswith("sample")
    files = [("files", (n, (SAMPLE / n).read_bytes(), "text/csv"))
             for n in ("material_master.csv", "plant_stock.csv", "po_lines.csv")]
    r = c.post("/api/import", data={"as_of": "2026-12-01"}, files=files)
    assert r.status_code == 200 and r.json()["plan"]["audit_ok"]
    r = c.post("/api/import", data={"as_of": "2026-12-01"}, files=files[:1])
    assert r.status_code == 422                       # required extracts missing
