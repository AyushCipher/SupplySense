# Data-quality report

**14 errors** (rows dropped) · **11 warnings** (loaded with a fix or assumption) · 8 info

| Extract | Rows in | Rows loaded |
|---|---:|---:|
| uom_conversions | 2 | 2 |
| vendor_master | 4 | 4 |
| material_master | 32 | 28 |
| plant_stock | 60 | 54 |
| po_lines | 28 | 22 |
| demand_history | 1982 | 1476 |

| Check | Severity | Count | Meaning |
|---|---|---:|---|
| `bad_date` | ERROR | 1 | A date field could not be parsed. |
| `missing_field` | ERROR | 2 | A required value is blank. |
| `orphan_material` | ERROR | 9 | Row references a material with no usable material-master record. |
| `unit_mismatch` | ERROR | 1 | Unit of measure differs from the base unit and no MARM conversion exists. |
| `unknown_currency` | ERROR | 1 | Price currency has no FX rate in the onboarding config. |
| `unknown_plant` | ERROR | 1 | Plant code (WERKS) is not in the onboarding plant map. |
| `default_used` | WARNING | 2 | A value was missing and an onboarding default was used. |
| `duplicate_key` | WARNING | 3 | The same business key appears more than once; first row kept. |
| `negative_stock` | WARNING | 1 | Negative unrestricted stock; treated as 0. |
| `no_history` | WARNING | 1 | No demand history; node planned with zero forecast. |
| `po_past_due` | WARNING | 1 | Open PO delivery date is before the planning date. |
| `short_history` | WARNING | 1 | Less demand history than requested; forecast is less reliable. |
| `vendor_conflict` | WARNING | 1 | A material has different fixed vendors across plants; most common used. |
| `leading_zeros` | INFO | 1 | Material numbers normalised (SAP ALPHA conversion, leading zeros stripped). |
| `po_closed` | INFO | 2 | PO line is delivery-complete or fully received; skipped. |
| `price_unit` | INFO | 3 | Standard price is per PEINH > 1 units; divided to get a per-unit cost. |
| `unit_converted` | INFO | 2 | Quantity converted to the base unit via MARM. |

## Examples

**bad_date**
- `po_lines.csv:26` 4500002007/00010: unrecognised date '31.02.2026'; row dropped

**missing_field**
- `material_master.csv:31` 100110@3000: STPRS is blank; row dropped
- `plant_stock.csv` 100101@3000: no stock record; on-hand 0 assumed

**orphan_material**
- `plant_stock.csv:52` 100109@3000/0001: no usable material-master record (missing, or dropped above); row dropped
- `plant_stock.csv:53` 100109@3000/0002: no usable material-master record (missing, or dropped above); row dropped
- `plant_stock.csv:58` 100110@3000/0001: no usable material-master record (missing, or dropped above); row dropped
- `plant_stock.csv:59` 100110@3000/0002: no usable material-master record (missing, or dropped above); row dropped
- `plant_stock.csv:61` 100999@1000/0001: no usable material-master record (missing, or dropped above); row dropped

**unit_mismatch**
- `po_lines.csv:28` 4500002009/00010: quantity in PAK, base unit is EA, no MARM conversion; row dropped

**unknown_currency**
- `material_master.csv:28` 100109@3000: currency USD has no FX rate; row dropped

**unknown_plant**
- `material_master.csv:33` 100101@4000: plant 4000 not in plant map; row dropped

**default_used**
- `material_master.csv:9` 100103@2000: PLIFZ blank; lead time 14 days assumed
- `vendor_master.csv` 100004: no expedite terms; assumed 3 days at 15% premium

**duplicate_key**
- `material_master.csv:32` 100104@1000: duplicate material x plant; first row kept
- `plant_stock.csv:60` 100101@1000/0001: duplicate material x plant x storage location; first row kept
- `po_lines.csv:25` 4500002006/00010: duplicate PO item; first row kept

**negative_stock**
- `plant_stock.csv:27` 100105@2000/0002: LABST -12 < 0; treated as 0

**no_history**
- `demand_history.csv` 100101@3000: no demand history in window; zero forecast

**po_past_due**
- `po_lines.csv:19` 4500002001/00010: due 2026-11-20, 11 days overdue, not received; assumed to arrive in 3 days

**short_history**
- `demand_history.csv` 100106@2000: history starts 2026-11-11, 20 of 56 days

**vendor_conflict**
- `material_master.csv` 100105: fixed vendors {'100001': 2, '100003': 1}; 100001 used for planning

**leading_zeros**
- `material_master.csv` MATNR: 32 material numbers had leading zeros stripped

**po_closed**
- `po_lines.csv:22` 4500002004/00010: fully received (900 of 900); skipped
- `po_lines.csv:23` 4500002005/00010: ELIKZ=X (delivery complete); skipped

**price_unit**
- `material_master.csv:20` 100107@1000: STPRS 118000 per 100 units -> 1180 per unit
- `material_master.csv:21` 100107@2000: STPRS 118000 per 100 units -> 1180 per unit
- `material_master.csv:22` 100107@3000: STPRS 118000 per 100 units -> 1180 per unit

**unit_converted**
- `plant_stock.csv:7` 100102@1000/0002: 64 KAR -> 2560 EA
- `po_lines.csv:29` 4500002010/00010: 20 KAR -> 800 EA
