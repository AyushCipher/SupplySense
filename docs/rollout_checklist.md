# Rollout checklist

Audience: the forward-deployed engineer and the customer's planning lead taking SupplySense from
first extract to daily use. Tick each box; anything unticked is a known risk, written down.

## Phase 0 – Before any data arrives
- [ ] Named owner on the customer side (planning lead) and an IT contact for extracts
- [ ] Agreed scope: plants, material groups, planning horizon (default 28 days)
- [ ] Data-handling agreement: where extracts are stored, who can see them, retention
- [ ] Decide whether the LLM is allowed on their data (if not: leave `GEMINI_API_KEY` unset; everything still works on templates and the rule-based copilot)
- [ ] Success metrics agreed **before** go-live, with today's baseline measured: e.g. stockouts per week, expedite spend, hours spent on exception triage

## Phase 1 – Onboarding the data (`docs/customer_onboarding.md`)
- [ ] Extracts received for all three required tables (material master, plant stock, PO lines)
- [ ] `onboarding.json` written: plant map, FX, defaults; defaults signed off by the planning lead
- [ ] Data-quality report: every ERROR fixed at source or accepted in writing
- [ ] Every WARNING assumption (defaults, past-due POs, vendor conflicts) confirmed
- [ ] Planner walk-through of the 5 largest stockout risks: planner agrees they are real
- [ ] Nightly extract job scheduled (same columns, same file names)

## Phase 2 – Shadow mode (2 weeks recommended)
- [ ] Auto-execution **off** in practice: planners see proposals but act in SAP as usual
- [ ] Each day, compare SupplySense proposals to what planners actually did; log disagreements
- [ ] Review every disagreement weekly: data problem, model gap, or planner knowledge the system lacks
- [ ] Copilot answers spot-checked; refusal rate noted (refusals are safe, but frequent ones need a look)
- [ ] Go/no-go meeting with the planning lead, using the disagreement log

## Phase 3 – Limited auto-approval
- [ ] Start with the conservative default policy (`APPROVAL_COST_THRESHOLD=50000`, `APPROVAL_MAX_RISK=0.40`)
- [ ] Agree which action types may auto-run. Note: the policy today is by cost and residual risk, not by action type; a per-type rule would be new work
- [ ] A human-decision SLA agreed for escalations (e.g. same day). Escalations nobody decides cost money; see the README governance sweep
- [ ] Daily check of the audit trail for the first week ("hash chain intact")
- [ ] Rollback plan known by everyone: set `APPROVAL_COST_THRESHOLD=0` and redeploy, so every spending action needs a planner (applies to new planning runs)

## Phase 4 – Steady state
- [ ] Weekly adoption review on `/adoption`: active planners, share of escalations decided, median time to approve, approvals vs rejections per planner
- [ ] Rejection reasons reviewed monthly; repeated reasons become rules or data fixes
- [ ] Policy thresholds revisited with the planning lead each quarter using real outcomes
- [ ] Runbook (`docs/runbook.md`) handed to customer IT; key rotation dates on a calendar
- [ ] Results against the Phase 0 baseline reported. Report them as measured, including where it did not help

## Exit criteria for "rolled out"
- [ ] ≥ 80% of escalations decided within the agreed SLA for 4 consecutive weeks
- [ ] Planning lead confirms in writing that proposals are trusted for the agreed action types
- [ ] No open ERRORs in the nightly data-quality report for 2 weeks
