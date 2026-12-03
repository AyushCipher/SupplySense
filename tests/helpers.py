from supplysense.models import CostModel, Node, PurchaseOrder, Scenario, Supplier


def tiny_scenario(on_hand_blr=20, on_hand_chn=800, po_revised=None, horizon=20):
    sup = {"SUP-1": Supplier("SUP-1", lead_time=10, expedite_lead_time=2, expedite_premium=0.2)}
    f = [10.0] * horizon
    nodes = {
        "SKU-01@BLR": Node("SKU-01", "BLR", on_hand_blr, f, 2.0, 600.0),
        "SKU-01@CHN": Node("SKU-01", "CHN", on_hand_chn, f, 2.0, 600.0),
    }
    pos = [PurchaseOrder("PO-1", "SKU-01", "BLR", 100, "SUP-1", promised_day=6, revised_day=po_revised)]
    return Scenario(seed=0, horizon=horizon, nodes=nodes, suppliers=sup,
                    sku_supplier={"SKU-01": "SUP-1"}, pos=pos, costs=CostModel(),
                    realized_demand={k: [10] * horizon for k in nodes},
                    realized_arrival={"PO-1": po_revised or 6})


def authed_client(store=None, username="alice", role="planner", app=None):
    """TestClient logged in as `username` on a fresh in-memory app (or the given one)."""
    from fastapi.testclient import TestClient
    from supplysense.api import create_app
    from supplysense.auth import hash_password
    from supplysense.store import MemoryStore
    if app is None:
        app = create_app(store or MemoryStore())
    st = app.state.store
    if not st.get_user(username):
        st.create_user(username, hash_password("password123"), role)
    c = TestClient(app)
    r = c.post("/api/login", json={"username": username, "password": "password123"})
    assert r.status_code == 200, r.text
    return c
