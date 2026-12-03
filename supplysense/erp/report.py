"""Data-quality report produced by every import."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field

ERROR, WARNING, INFO = "ERROR", "WARNING", "INFO"

CHECK_HELP = {
    "missing_file": "A required extract file is absent.",
    "missing_column": "A mapped SAP column is absent from the file header.",
    "missing_field": "A required value is blank.",
    "bad_number": "A numeric field could not be parsed.",
    "bad_date": "A date field could not be parsed.",
    "duplicate_key": "The same business key appears more than once; first row kept.",
    "unknown_plant": "Plant code (WERKS) is not in the onboarding plant map.",
    "orphan_material": "Row references a material with no usable material-master record.",
    "unit_mismatch": "Unit of measure differs from the base unit and no MARM conversion exists.",
    "unit_converted": "Quantity converted to the base unit via MARM.",
    "unknown_currency": "Price currency has no FX rate in the onboarding config.",
    "price_unit": "Standard price is per PEINH > 1 units; divided to get a per-unit cost.",
    "negative_stock": "Negative unrestricted stock; treated as 0.",
    "po_past_due": "Open PO delivery date is before the planning date.",
    "po_closed": "PO line is delivery-complete or fully received; skipped.",
    "default_used": "A value was missing and an onboarding default was used.",
    "vendor_conflict": "A material has different fixed vendors across plants; most common used.",
    "leading_zeros": "Material numbers normalised (SAP ALPHA conversion, leading zeros stripped).",
    "short_history": "Less demand history than requested; forecast is less reliable.",
    "no_history": "No demand history; node planned with zero forecast.",
}


@dataclass
class Issue:
    check: str
    severity: str
    file: str
    row: int | None          # CSV line number (header is line 1), None for file-level issues
    key: str
    message: str


@dataclass
class QualityReport:
    rows_in: dict[str, int] = field(default_factory=dict)
    rows_loaded: dict[str, int] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)

    def add(self, check: str, severity: str, file: str, row: int | None, key: str, message: str) -> None:
        self.issues.append(Issue(check, severity, file, row, key, message))

    def counts(self) -> dict[str, int]:
        return dict(Counter(i.check for i in self.issues))

    def by_severity(self) -> dict[str, int]:
        return {s: sum(i.severity == s for i in self.issues) for s in (ERROR, WARNING, INFO)}

    def to_dict(self) -> dict:
        return {"rows_in": self.rows_in, "rows_loaded": self.rows_loaded,
                "by_severity": self.by_severity(), "by_check": self.counts(),
                "check_help": {c: CHECK_HELP.get(c, "") for c in self.counts()},
                "check_severity": {i.check: i.severity for i in self.issues},
                "issues": [asdict(i) for i in self.issues]}

    def to_markdown(self, max_examples: int = 5) -> str:
        sev = self.by_severity()
        lines = ["# Data-quality report", "",
                 f"**{sev[ERROR]} errors** (rows dropped) · **{sev[WARNING]} warnings** "
                 f"(loaded with a fix or assumption) · {sev[INFO]} info", "",
                 "| Extract | Rows in | Rows loaded |", "|---|---:|---:|"]
        for t, n in self.rows_in.items():
            lines.append(f"| {t} | {n} | {self.rows_loaded.get(t, 0)} |")
        lines += ["", "| Check | Severity | Count | Meaning |", "|---|---|---:|---|"]
        order = {ERROR: 0, WARNING: 1, INFO: 2}
        seen: dict[str, str] = {}
        for i in self.issues:
            seen.setdefault(i.check, i.severity)
        for chk, s in sorted(seen.items(), key=lambda kv: (order[kv[1]], kv[0])):
            lines.append(f"| `{chk}` | {s} | {self.counts()[chk]} | {CHECK_HELP.get(chk, '')} |")
        lines += ["", "## Examples", ""]
        for chk in sorted(seen, key=lambda c: (order[seen[c]], c)):
            ex = [i for i in self.issues if i.check == chk][:max_examples]
            lines.append(f"**{chk}**")
            for i in ex:
                where = f"{i.file}:{i.row}" if i.row else i.file
                lines.append(f"- `{where}` {i.key}: {i.message}")
            lines.append("")
        return "\n".join(lines)
