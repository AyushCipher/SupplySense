# How a new customer is onboarded

Audience: the forward-deployed engineer setting SupplySense up on a customer's SAP data.
Goal: from "here are our extracts" to a first planning run the planners trust, with every
data problem written down instead of silently patched.

> The sample used below (`samples/sap_extract_messy/`) is **synthetic**. Its defects are
> injected on purpose and listed in `samples/sap_extract_messy/DEFECTS.md`.

## 1. Ask for these extracts

One CSV per table, comma- or semicolon-delimited, header row with SAP field names.
SE16N / SQVI exports or a nightly BW/ODP job both work.

| File | SAP source | Required columns | Optional columns |
|---|---|---|---|
| `material_master.csv` | MARA + MARC + MBEW, one row per material × plant | MATNR, WERKS, STPRS | MAKTX, MEINS, PLIFZ, LIFNR, PEINH, WAERS |
| `plant_stock.csv` | MARD, one row per material × plant × storage location | MATNR, WERKS, LABST | LGORT, MEINS |
| `po_lines.csv` | EKPO + EKET (+ EKES confirmations) | EBELN, MATNR, WERKS, MENGE, EINDT | EBELP, LIFNR, MEINS, WEMNG, EKES_EINDT, ELIKZ |
| `vendor_master.csv` | LFA1 + expedite terms (often a Z-table) | LIFNR | NAME1, ZEXP_DAYS, ZEXP_PREM |
| `uom_conversions.csv` | MARM | MATNR, MEINH, UMREZ, UMREN | — |
| `demand_history.csv` | MSEG goods issues (mvt 601) or sales history, ≥ 56 days | MATNR, WERKS, BUDAT, MENGE | MEINS |

The first three are required; without them the import stops. The others are optional, and
each gap is logged with the default that replaced it.

## 2. Write the onboarding config (no code changes)

`onboarding.json` next to the extracts:

```json
{
  "as_of": "2026-12-01",
  "plants": {"1000": "BLR", "2000": "CHN", "3000": "HYD"},
  "fx_to_inr": {"INR": 1.0},
  "default_lead_time_days": 14,
  "default_expedite_days": 3,
  "default_expedite_premium": 0.15,
  "past_due_assume_days": 3
}
```

- **plants**: the plant codes in scope. Rows for any other plant are rejected, not guessed.
- **fx_to_inr**: add a rate per currency the customer prices in. Rows in a currency with no rate are rejected.
- **defaults**: agree on these with the customer's planning lead and write the agreement down. Every use is logged.
- **columns / files**: if their extract uses other headers (e.g. `Material` instead of `MATNR`)
  or other file names, override `columns` / `files`. Required fields are checked against the
  mapped names, so this is a config change only (see
  `tests/test_erp.py::test_new_customer_is_a_config_change_not_a_code_change`).

## 3. Run the import and read the data-quality report

```bash
python -m supplysense.erp samples/sap_extract_messy            # report + first planning run
python -m supplysense.erp path/to/extract --no-plan            # report only
```

This writes `dq_report.md` (for people) and `dq_report.json` (for tooling). The API
equivalents are `POST /api/import` (multipart upload) and `POST /api/import/sample`.

Severity tells you what happened to each row:

| Severity | Meaning | What to do |
|---|---|---|
| ERROR | Row dropped; planning on it would be unsafe | Fix at source, or agree it is out of scope |
| WARNING | Row loaded with a stated fix or assumption | Confirm the assumption with the customer |
| INFO | Normalisation that needs no decision | Nothing; keep for traceability |

### Checks and their usual root causes

| Check | Typical root cause in SAP |
|---|---|
| `leading_zeros` | MATNR exported with and without ALPHA conversion in different reports |
| `duplicate_key` | Extract joined to a 1:n table (e.g. MBEW valuation types) |
| `unknown_plant` | Extract not filtered to in-scope plants |
| `missing_field` / `default_used` | PLIFZ not maintained in MARC; no fixed vendor; no stock row |
| `unknown_currency` | Imported material priced in foreign currency |
| `price_unit` | STPRS maintained per 100 or 1,000 units (PEINH) |
| `unit_mismatch` / `unit_converted` | PO or stock in an order unit (KAR, PAK) without a MARM entry |
| `negative_stock` | Goods issue posted before goods receipt; negative stock allowed in the plant |
| `po_past_due` | Open PO never receipted or closed: either really late or stale |
| `po_closed` | ELIKZ set or fully received; correctly ignored |
| `vendor_conflict` | Different fixed vendors per plant; SupplySense plans one vendor per material |
| `short_history` / `no_history` | New material/plant, or the history extract was cut short |

On the sample extract the importer reports **14 errors, 11 warnings and 8 info** across
2,108 input rows (`samples/sap_extract_messy/dq_report.md`).

## 4. Review the first planning run with a planner

The CLI prints the exceptions and proposals from the first planning run. Sit with one planner and go through:

1. **Past-due POs.** Each one should be "really late" (keep it) or "stale" (close it in SAP).
2. **The 5 largest stockout risks.** Does the planner agree they are at risk? If not, the
   history or the stock extract is usually the problem, not the planning logic.
3. **Defaults in use.** Every `default_used` line is a number someone should confirm.

Re-run the import after each fix at source. The report is the punch list; onboarding is done
when ERRORs are zero or explicitly accepted, and every WARNING is confirmed.

## 5. Go live

Follow `docs/rollout_checklist.md` (shadow mode first, then auto-approval at the
conservative default threshold).

## Known limits of the connector

- CSV extracts only. There is no live RFC/OData/BAPI connection; a nightly extract job is assumed.
- One vendor per material (most common fixed vendor across plants).
- Supplier lead time per vendor is the median PLIFZ of its materials.
- No MOQ, rounding value or capacity constraints are read yet.
- The forecast comes from demand history (recent level × weekday profile), not from APO/IBP forecasts.
