"""Exposes SupplySense over the Model Context Protocol (stdio).

External agents get read + what-if access only (scope `mcp_client`). They cannot
submit proposals, approve, or execute: those stay inside the governed pipeline
and the human approval queue.  Run:  python -m supplysense.mcp_server
"""
from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from .data_gen import generate
from .pipeline import PlanRun
from .tools import ROLE_SCOPES

mcp = FastMCP("supplysense")
_run: dict[str, PlanRun] = {}


def _current() -> PlanRun:
    if "r" not in _run:
        _run["r"] = PlanRun(generate(7)).run()
    return _run["r"]


def _tok() -> str:
    r = _current()
    return r.issuer.issue("mcp_client", ROLE_SCOPES["mcp_client"])


@mcp.tool()
def run_planning(seed: int = 7) -> dict:
    """Run a full planning cycle on scenario `seed` and return the summary."""
    _run["r"] = PlanRun(generate(seed)).run()
    return _run["r"].summary()


@mcp.tool()
def list_exceptions(kind: str | None = None) -> list[dict]:
    """List detected exceptions. kind: STOCKOUT_RISK | LATE_PO | EXCESS_INVENTORY."""
    return [e.to_dict() for e in _current().exceptions if kind is None or e.kind == kind]


@mcp.tool()
def list_proposals(status: str | None = None) -> list[dict]:
    """List agent proposals, optionally filtered by status (e.g. PENDING_APPROVAL)."""
    return [{k: p[k] for k in ("prop_id", "exc_id", "key", "action", "status", "explanation")}
            for p in _current().proposals if status is None or p["status"] == status]


@mcp.tool()
def get_node(key: str) -> dict:
    """Inventory, forecast and cost for one SKU at one warehouse, e.g. 'SKU-06@HYD'."""
    return _current().tools.read_node(_tok(), key)


@mcp.tool()
def what_if(action: dict) -> dict:
    """Simulate an action without committing it. Types: EXPEDITE_PO, NEW_ORDER,
    TRANSFER, DEFER_PO, NO_ACTION (same fields as proposals)."""
    return _current().tools.what_if(_tok(), action)


@mcp.tool()
def audit_status() -> dict:
    """Verify the hash-chained audit log."""
    ok, bad = _current().audit.verify()
    return {"chain_ok": ok, "first_bad_seq": bad, "entries": len(_current().audit.entries)}


if __name__ == "__main__":
    mcp.run()
