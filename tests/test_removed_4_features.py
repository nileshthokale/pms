"""Regression & removal verification for the 4 removed PMS features.

Removed features:
  (2)  Multi-Payment Split
  (5)  Composition Mode
  (10) Duplicate Master Merge
  (13) Udhari Partial Payment Allocation

Always runs against an isolated copy of the DB (via PHARMACY_DB).
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from database import connection, master_merge_dao
from database.customer_receipt_dao import CustomerReceiptDAO
from database.day_end_dao import DayEndDAO
from database.document_printing import _document_lines, _receipt_data
from database.sales_dao import SalesDAO
from database.sales_reports_dao import SalesReportsDAO
from database.settings_dao import GST_MODE_REGULAR, SettingsDAO, is_composition_sale_record
from screens.counter_sale import _SalePanel, SalesBillReviewDialog
from screens.customer_receipt import CustomerReceiptPage, _CustomerReceiptEntryDialog
from screens.purchase_invoice import _InvoiceDialog
from screens.shop_settings import ShopSettingsPage
from ui.menu_data import MENUS


REPO_ROOT = Path(__file__).resolve().parent.parent
BACKUP_DB = REPO_ROOT / "backups" / "pharmacy_pre_remove4_20261230_131451.db"


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _tb_diff(db_path: Path) -> float:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(debit_amount), 0.0) - COALESCE(SUM(credit_amount), 0.0)
            FROM journal_entry_lines
            """
        ).fetchone()
        if row and row[0] is not None:
            return round(float(row[0]), 2)
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()
    from database.ledger_dao import LedgerDAO
    tb = LedgerDAO.get_trial_balance()
    return round(float(tb.get("total_debit", 0.0)) - float(tb.get("total_credit", 0.0)), 2)


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    src = BACKUP_DB if BACKUP_DB.exists() else REPO_ROOT / "data" / "pharmacy.db"
    assert src.exists(), f"Missing source DB: {src}"
    dst = tmp_path / "pharmacy_remove4_test.db"
    shutil.copy2(src, dst)
    monkeypatch.setenv("PHARMACY_DB", str(dst))
    monkeypatch.setenv("PHARMACY_TEST_PROTECTED_DB", str(REPO_ROOT / "data" / "pharmacy.db"))
    connection.set_db_path(str(dst)) if hasattr(connection, "set_db_path") else None
    connection.init_database()
    yield dst


def test_remove_2_multi_payment_split_gone_and_old_bills_intact(isolated_db: Path):
    _app()
    panel = _SalePanel()
    review = SalesBillReviewDialog(panel)
    try:
        modes = [panel.sale_type_combo.itemText(i) for i in range(panel.sale_type_combo.count())]
        assert "Split" not in modes
        assert "Cash" in modes
        assert review._payment_split_group.isHidden()

        # Verify single-mode entry bar exists
        assert hasattr(panel, "_entry_bar")

        # Day-end & Daily profit reports expose single-mode totals only
        summary = DayEndDAO.get_sales_summary("2026-12-29")
        assert "counter_sales" in summary
        assert "upi_sales" not in summary
        assert "card_sales" not in summary

        dp = SalesReportsDAO.get_daily_profit_calculation("2026-12-29", "2026-12-29")
        assert "upi_sales" not in dp
        assert "card_sales" not in dp

        # Old split bill stays readable with its stored DB values & no split line on print
        conn = sqlite3.connect(str(isolated_db))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT id, net_amount, paid_amount, cash_amount, upi_amount, card_amount, credit_amount "
                "FROM sales_invoices ORDER BY id DESC LIMIT 1"
            ).fetchone()
            assert row is not None
            inv = SalesDAO.get_by_id(row["id"])
            assert inv is not None
            assert float(inv["net_amount"]) == float(row["net_amount"])
            lines = _document_lines("Sales Bill", inv, inv.get("items") or [])
            assert not any("Payment Split:" in str(ln) for ln in lines)
        finally:
            conn.close()
    finally:
        review.close()
        panel.close()


def test_remove_5_composition_mode_gone_and_always_regular(isolated_db: Path):
    _app()
    assert SettingsDAO.get_gst_mode() == GST_MODE_REGULAR
    assert SettingsDAO.is_composition_mode() is False
    assert SettingsDAO.set_gst_mode("composition") == GST_MODE_REGULAR
    assert SettingsDAO.get_gst_mode() == GST_MODE_REGULAR
    assert is_composition_sale_record({"is_composition": 1}) is False

    page = ShopSettingsPage()
    try:
        assert not hasattr(page, "gst_mode_combo")
        assert not hasattr(page, "mode_history_table")
        assert hasattr(page, "gst_on_free_qty_combo")
        assert hasattr(page, "dl_20_expiry_edit")
    finally:
        page.close()

    purch = _InvoiceDialog()
    try:
        assert purch._is_composition_mode() is False
    finally:
        purch.close()


def test_remove_10_duplicate_master_merge_disabled(isolated_db: Path):
    master_items = [item for item in MENUS["Master"]]
    assert "Duplicate Master Merge" not in master_items
    assert not any("Merge" in str(item) for item in master_items)

    with pytest.raises(RuntimeError, match="removed"):
        master_merge_dao.merge_masters("customer", 1, 2, reason="test")


def test_remove_13_udhari_partial_allocation_ui_gone_and_records_readable(isolated_db: Path):
    _app()
    page = CustomerReceiptPage()
    try:
        assert page._hist_table.columnCount() == 8
        headers = [page._hist_table.horizontalHeaderItem(i).text() for i in range(8)]
        assert not any("Advance" in h for h in headers)
    finally:
        page.close()

    dlg = _CustomerReceiptEntryDialog()
    try:
        assert not hasattr(dlg, "alloc_mode_combo")
        assert not hasattr(dlg, "advance_available_label")
        assert not hasattr(dlg, "_apply_adv_btn")
        assert not hasattr(dlg, "_tot_adv_lbl")
    finally:
        dlg.close()

    # Check existing receipt print has no allocation/advance lines
    conn = sqlite3.connect(str(isolated_db))
    conn.row_factory = sqlite3.Row
    try:
        rc = conn.execute("SELECT id FROM customer_receipts ORDER BY id DESC LIMIT 1").fetchone()
        if rc:
            rec, items = _receipt_data(rc["id"])
            assert "allocations" not in rec
            lines = _document_lines("Customer Receipt", rec, items)
            assert not any("Bill Allocations" in str(ln) or "Advance" in str(ln) for ln in lines)
        # Dormant tables remain readable
        for tbl in ("customer_receipt_allocations", "customer_advance_applications"):
            cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            assert cnt >= 0
    finally:
        conn.close()


def test_trial_balance_diff_unchanged(isolated_db: Path):
    # Ensure Trial Balance diff remains exactly -273666.00 (no data/ledger mutation)
    diff = round(float(master_merge_dao.get_trial_balance_diff()), 2)
    assert diff == -273666.00, f"Unexpected TB diff: {diff}"
