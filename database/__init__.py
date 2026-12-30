"""Lazy database package exports to keep application startup fast."""
from importlib import import_module

_LAZY_EXPORTS = {
    "get_connection": ("connection", "get_connection"),
    "init_database": ("connection", "init_database"),
    "CompanyDAO": ("company_dao", "CompanyDAO"),
    "UnitDAO": ("unit_dao", "UnitDAO"),
    "DrugDAO": ("drug_dao", "DrugDAO"),
    "SupplierDAO": ("supplier_dao", "SupplierDAO"),
    "CustomerDAO": ("customer_dao", "CustomerDAO"),
    "DoctorDAO": ("doctor_dao", "DoctorDAO"),
    "ItemDAO": ("item_dao", "ItemDAO"),
    "CategoryDAO": ("category_dao", "CategoryDAO"),
    "PurchaseDAO": ("purchase_dao", "PurchaseDAO"),
    "StockDAO": ("stock_dao", "StockDAO"),
    "SalesDAO": ("sales_dao", "SalesDAO"),
    "CreditNoteDAO": ("credit_note_dao", "CreditNoteDAO"),
    "DebitNoteDAO": ("debit_note_dao", "DebitNoteDAO"),
    "SupplierPaymentDAO": ("supplier_payment_dao", "SupplierPaymentDAO"),
    "CustomerReceiptDAO": ("customer_receipt_dao", "CustomerReceiptDAO"),
    "LedgerDAO": ("ledger_dao", "LedgerDAO"),
    "JournalDAO": ("journal_dao", "JournalDAO"),
    "DoctorReportsDAO": ("doctor_reports_dao", "DoctorReportsDAO"),
    "AuditLogDAO": ("audit_log_dao", "AuditLogDAO"),
    "RecallReportDAO": ("recall_report_dao", "RecallReportDAO"),
}

__all__ = list(_LAZY_EXPORTS.keys())


def __getattr__(name: str):
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    mod = import_module(f".{mod_name}", __name__)
    value = getattr(mod, attr_name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
