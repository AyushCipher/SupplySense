from supplysense.detect import EXCESS, LATE_PO, STOCKOUT, detect
from tests.helpers import tiny_scenario


def test_detects_stockout_late_po_and_excess():
    scn = tiny_scenario(on_hand_blr=20, on_hand_chn=5000, po_revised=12)
    kinds = {(e.kind, e.key) for e in detect(scn)}
    assert (STOCKOUT, "SKU-01@BLR") in kinds
    assert (LATE_PO, "SKU-01@BLR") in kinds
    assert (EXCESS, "SKU-01@CHN") in kinds


def test_on_time_po_is_not_flagged_late():
    scn = tiny_scenario(po_revised=None)
    assert not any(e.kind == LATE_PO for e in detect(scn))


def test_zero_forecast_stock_is_finite_excess():
    import json
    from helpers import tiny_scenario
    from supplysense.detect import EXCESS, detect
    scn = tiny_scenario()
    scn.nodes["SKU-01@CHN"].forecast = [0.0] * scn.horizon
    ex = [e for e in detect(scn) if e.key == "SKU-01@CHN"]
    assert ex and ex[0].kind == EXCESS and ex[0].detail["end_cover_days"] is None
    json.dumps([e.to_dict() for e in ex], allow_nan=False)       # must be valid JSON
