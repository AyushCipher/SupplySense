import pytest
from supplysense.governance import AuditLog, AuthError, IdentityIssuer
from supplysense.state import PlanState
from supplysense.tools import ROLE_SCOPES, ToolRegistry
from tests.helpers import tiny_scenario


def make():
    scn = tiny_scenario()
    iss = IdentityIssuer(b"s" * 32)
    reg = ToolRegistry(scn, PlanState(scn), AuditLog(), iss)
    return scn, iss, reg


def test_scope_is_enforced_and_denial_is_audited():
    scn, iss, reg = make()
    tok = iss.issue("rebalance", ROLE_SCOPES["rebalance"])
    with pytest.raises(AuthError):
        reg.read_supplier(tok, "SKU-01")          # rebalance has no supplier:read
    assert reg.audit.entries[-1]["event"] == "tool_denied"


def test_agents_cannot_execute():
    scn, iss, reg = make()
    tok = iss.issue("replenishment", ROLE_SCOPES["replenishment"])
    with pytest.raises(AuthError):
        reg.execute(tok, "PR-001")


def test_execute_requires_approval_and_is_idempotent():
    scn, iss, reg = make()
    agent = iss.issue("replenishment", ROLE_SCOPES["replenishment"])
    execu = iss.issue("executor", ROLE_SCOPES["executor"])
    act = {"type": "NEW_ORDER", "key": "SKU-01@BLR", "qty": 50, "arrival_day": 2, "expedited": True}
    reg.submit_proposal(agent, {"prop_id": "PR-1", "action": act, "status": "PENDING_APPROVAL"})
    with pytest.raises(AuthError):
        reg.execute(execu, "PR-1")
    reg.proposals["PR-1"]["status"] = "APPROVED"
    assert reg.execute(execu, "PR-1")["executed"]
    assert not reg.execute(execu, "PR-1")["executed"]       # second call is a no-op
    assert reg.exec_state.arrivals("SKU-01@BLR")[2] == 50   # applied exactly once


def test_what_if_transfer_helps_receiver():
    scn, iss, reg = make()
    tok = iss.issue("rebalance", ROLE_SCOPES["rebalance"])
    wi = reg.what_if(tok, {"type": "TRANSFER", "from_key": "SKU-01@CHN", "to_key": "SKU-01@BLR",
                           "key": "SKU-01@BLR", "qty": 60, "arrival_day": 2})
    assert wi["exposure_after"] < wi["exposure_before"] and wi["net_benefit"] > 0
