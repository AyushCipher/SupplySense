# SupplySense – agentic exception management for supply chain planners

Supply chain planners spend much of their day finding and fixing exceptions:
items about to stock out, suppliers slipping delivery dates, and stock piling up
where it isn't needed. SupplySense detects those exceptions, has specialist agents
propose fixes (expedite, transfer between warehouses, reorder, defer), scores every
option with the same cost model, runs the safe ones automatically, and puts the
rest in front of a planner, with a tamper-evident record of everything that happened.

**Design rule: deterministic planning math decides; the LLM only explains.**
Every number that drives a decision comes from tested code. The LLM writes the
plain-English explanation and supplier emails, and its text is rejected if it
contains any number the planner didn't compute.

---

## Results (200 synthetic scenarios, scored against a hidden future)

Each scenario is 12 SKUs × 3 warehouses (BLR, CHN, HYD) over a 28-day horizon with
open purchase orders from 4 suppliers. The system sees the **forecast** and
**supplier ETA revisions**; it is scored on **realized** demand (forecast error plus
unannounced demand shocks) and **actual** PO arrival days, which it never sees.
`tests/test_pipeline.py::test_no_lookahead_agents_never_see_the_future` proves
that scrambling the hidden future changes no decision.

### Business outcome (mean per scenario, paired comparison)

| Policy | Total cost (INR) | Fill rate | Lost units | Action spend (INR) |
|---|---:|---:|---:|---:|
| Do nothing | 31,38,202 | 76.7% | 5,978 | 0 |
| Textbook reorder point | 23,27,087 | 85.3% | 3,780 | 11,270 |
| Reorder point + rush orders | 25,94,944 | 86.9% | 3,364 | 4,44,615 |
| **SupplySense, auto-approved actions only** | **21,65,342** | **88.4%** | **2,992** | 85,730 |
| **SupplySense, all proposals approved** | **14,67,524** | **95.1%** | **1,275** | 1,74,040 |

- **36.9% lower total cost than the reorder-point baseline** (mean saving ₹8.60 lakh per scenario,
  95% bootstrap CI ₹8.02–9.21 lakh), cheaper in **200 of 200** scenarios.
- Against the stronger rush-order baseline: **43.4% lower cost** (CI ₹10.6–12.0 lakh).
  Rushing blindly is *worse* than plain reorder point; the gain comes from comparing
  options (a transfer is often far cheaper than a rush order), not from spending more.
- Even if a human **never** approves anything escalated, auto-approved actions alone
  beat the baseline by ₹1.62 lakh per scenario (CI ₹0.78–2.38 lakh).
- 24.4% of spending actions are escalated to a human.

Total cost = action spend + lost margin (40% of unit cost per unmet unit, lost sales)
+ carrying cost (25% per year) including 30 days of carrying on ending stock.

### Detection quality (vs realized outcomes)

| Exception | Precision | Recall |
|---|---:|---:|
| Stockout risk | 0.969 | 0.949 |
| Late purchase order | 0.821 | 0.809 |
| Excess inventory | 0.839 | 0.958 |

Recall on stockouts caused by **unannounced** demand shocks is lower: **0.784**.
Late-PO precision and recall are capped by the data, by design: about 20% of truly late suppliers
never send a revised ETA, and some revised ETAs are false alarms.

### Governance trade-off (approval policy sweep, 40 scenarios each)

How much value runs unattended depends on what you allow without a human.
"Auto-only saving" assumes escalated actions are **never** approved (worst case).

| Cost threshold | Max remaining stockout risk | Escalated | Auto-only saving vs baseline (INR) |
|---:|---:|---:|---:|
| 10,000 | 40% | 34.9% | −1,30,395 (CI −3.3 to +0.8 lakh) |
| **50,000** | **40% (default)** | **25.3%** | **1,76,172 (CI −0.5 to +4.1 lakh)** |
| 50,000 | 70% | 20.1% | 2,66,991 (CI +0.3 to +5.0 lakh) |
| 50,000 | off | 3.5% | 6,61,738 (CI +4.6 to +8.6 lakh) |
| 2,00,000 | off | 0.3% | 9,40,095 (CI +7.8 to +11.0 lakh) |

The conservative default escalates exactly the high-value rescue actions. That is
the right default for a first deployment, but it only pays off if planners act on
the queue quickly. Reproduce everything with `python -m supplysense.evaluate --n 200 --sweep`.

---

## Architecture

```mermaid
flowchart LR
    D[Forecast, inventory,<br/>POs, supplier ETAs] --> X[Detect<br/>deterministic rules]
    X --> S[Supervisor]
    S --> R[Replenishment agent]
    S --> B[Rebalance agent]
    S --> E[Excess agent]
    S --> P[Supplier agent]
    R & B & E & P -->|scoped, signed calls| T[Tool layer<br/>reads, what-if, proposals]
    T --> W[What-if cost model]
    S --> G{Approval policy}
    G -->|within policy| EX[Executor]
    G -->|over threshold or risky| H[Planner queue<br/>dashboard]
    H --> EX
    T & EX & H --> A[(Hash-chained<br/>audit log)]
    S --> L[LLM: explanations<br/>and supplier emails only]
    T -. read + what-if only .-> M[MCP server<br/>for external agents]
```

| Module | Role |
|---|---|
| `planning.py` | Safety stock, lost-sales simulation, stockout probability (normal approximation) |
| `detect.py` | Stockout risk (P ≥ 0.35), late PO (ETA slip ≥ 3 days), excess (> 60 days of cover) |
| `agents.py` | Specialists that generate candidate actions through tools; no direct state access |
| `tools.py` | Scoped tool layer: every call checks a signed agent identity and is audited; idempotent execution |
| `pipeline.py` | Supervisor: route, score every candidate, stack up to 2 actions per stockout, apply policy, execute |
| `governance.py` | HMAC-signed short-lived agent identities, hash-chained audit log, approval policy |
| `llm.py` | Explanations and supplier email drafts; number-grounding guard; template fallback |
| `evaluate.py` | Paired evaluation against hidden realized outcomes, bootstrap CIs, policy sweep |
| `api.py` + `static/` | FastAPI service and planner dashboard (approve/reject, projection chart, audit view) |
| `mcp_server.py` | MCP server exposing read and what-if tools; no approve or execute tools by design |

### Agent permissions

| Role | Scopes |
|---|---|
| replenishment | inventory, POs, supplier, what-if, propose |
| rebalance | inventory, what-if, propose |
| supplier | POs, supplier, what-if, propose |
| excess | inventory, POs, what-if, propose |
| executor | execute approved proposals only |
| mcp_client | inventory, POs, supplier, what-if (read-only) |

No agent can execute. The executor refuses anything not approved, and re-running an
execution is a no-op.

---

## Run it

```bash
pip install -r requirements.txt
pytest -q                                   # 24 tests
python -m supplysense.run --seed 7          # planner digest in the terminal
uvicorn supplysense.api:app --reload        # dashboard at http://127.0.0.1:8000
python -m supplysense.evaluate --n 200 --sweep
python -m supplysense.mcp_server            # MCP over stdio
```

Optional: set `GEMINI_API_KEY` to have Gemini write explanations. Without it, or if
the model's text contains an ungrounded number, deterministic templates are used.

---

## Design decisions

- **Rules decide, LLM explains.** Replenishment decisions move money. They must be
  reproducible, testable and explainable to an auditor, so they come from planning
  math. The LLM adds readability, not authority.
- **Score every option with one cost model.** Agents propose; the supervisor compares
  all candidates on expected lost margin + carrying cost + action cost. This is why
  the system beats a rush-order baseline that spends 2.5× more.
- **Greedy two-step plans.** After committing the best action, specialists are asked
  again against the updated plan, so a transfer now plus a reorder later can both be
  chosen. Approval then judges the whole plan's remaining risk, but cost-based
  escalations are never relaxed.
- **Honest ground truth.** Truth labels come from realized demand and actual arrivals,
  generated separately from the forecast, with unannounced shocks and noisy supplier
  signals, so detection is a real prediction problem rather than a lookup of the generator's labels.

## Limitations (read before quoting numbers)

- **Synthetic data.** Demand, costs and supplier behaviour are simulated. No real ERP
  or customer data has been used. Some scenarios include very low starting cover, which
  makes many stockouts easy to detect.
- **One planning cycle, single echelon.** Decisions are made once at day 0; there is no
  rolling re-planning, no multi-echelon network, no capacity or MOQ constraints.
- **Greedy, not optimal.** Exceptions are handled in priority order with at most two
  actions per stockout. A MILP or full APS solver could do better; the baselines here
  are textbook policies, **not** a commercial planning system.
- **Execution assumed reliable.** Expedites and transfers arrive when promised.
- **LLM path not evaluated live.** All evaluation runs use templates. The Gemini path and
  its grounding guard are unit-tested with fake model outputs only.
- **Single process, in-memory state.** No database, auth for human users, or multi-tenant
  isolation yet.

## Next steps

Rolling weekly re-planning; a real dataset (e.g. M5 demand) with supplier lead-time
variability; MOQ and capacity constraints; a MILP plan as an upper-bound comparison;
a live LLM evaluation of explanation quality; Postgres-backed state and user auth.
