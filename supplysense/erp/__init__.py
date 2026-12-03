"""ERP connector: turns SAP-style table extracts into a SupplySense Scenario plus a
data-quality report. See docs/customer_onboarding.md."""
from .config import ErpConfig
from .importer import ImportResult, import_extracts
from .report import Issue, QualityReport

__all__ = ["ErpConfig", "ImportResult", "import_extracts", "Issue", "QualityReport"]
