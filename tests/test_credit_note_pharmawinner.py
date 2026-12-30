"""Tests for PharmaWinner-style Credit Note entry flow, price factors, ledger checkbox, GST reversal, and legacy reopen."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtWidgets import QApplication, QMessageBox

app = QApplication.instance() or QApplication(sys.argv)

from database import auth, financial_year
from database.account_roles import (
    ROLE_OUTPUT_CGST,
    ROLE_OUTPUT_IGST,
    ROLE_OUTPUT_SGST,
    ROLE_SALES_RETURN,
    ensure_system_ledgers,
)
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import CreditNoteDAO, normalize_price_factor
from database.customer_dao import CustomerDAO
from database.item_dao import ItemDAO
from database.ledger_dao import LedgerDAO
from database.settings_dao import SettingsDAO
from database.trial_balance_dao import TrialBalanceDAO
from database.unit_dao import UnitDAO
from screens.credit_note import _CreditNoteEntryDialog


def _temp_db_path(prefix: str) -> str:
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".db")
    os.close(fd)
    os.remove(path)
    return path


def _cleanup_db(path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


class TestCreditNotePharmaWinner(unittest.TestCase):
    def setUp(self):
        auth.session.logout()
        self.db_path = _temp_db_path("test_cn_pw_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        init_database()
        ensure_system_ledgers()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()
        SettingsDAO.save_shop_profile(
            shop_name="TEST PHARMACY",
            shop_gstin="27AABCU9603R1ZM",
            shop_state="MAHARASHTRA",
            shop_state_code="27",
        )
        self.admin = auth.create_first_admin("admin_pw", "AdminPass#2026")
        auth.session.login("admin_pw", "AdminPass#2026")

        self.comp = CompanyDAO.insert("PW Pharma", "PW")
        self.unit = UnitDAO.insert("Strip")
        self.cust_mh = CustomerDAO.insert("MH CUST", state="MAHARASHTRA", gstin="27WXYZP1234Q1Z9")
        self.cust_gj = CustomerDAO.insert("GJ CUST", state="GUJARAT", gstin="24WXYZP1234Q1Z2")

        # Pack 10, Rate=80, MRP=120, GST=5%
        self.item_id = ItemDAO.insert(
            item_name="DOLO 650 PW",
            unit_id=self.unit,
            company_id=self.comp,
            pack_size="10",
            tax_structure="5",
            rate=80.0,
            mrp=120.0,
        )
        today = date.today()
        self.today_str = today.isoformat()
        self.good_exp = (today + timedelta(days=400)).isoformat()
        self.expired_exp = (today - timedelta(days=20)).isoformat()

        conn = get_connection()
        try:
            self.batch_good = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'PW-GOOD', ?, '10', 120.0, 80.0, 75.0, 50.0)",
                (self.item_id, self.good_exp),
            ).lastrowid
            self.batch_exp = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'PW-EXP', ?, '10', 120.0, 80.0, 75.0, 10.0)",
                (self.item_id, self.expired_exp),
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        auth.session.logout()
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    def _batch(self, bid: int) -> dict:
        conn = get_connection()
        try:
            return dict(conn.execute("SELECT * FROM stock_batches WHERE id = ?", (bid,)).fetchone())
        finally:
            conn.close()

    def _ledger_nets(self, cn_id: int) -> dict[int, float]:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT ledger_id, SUM(debit) - SUM(credit) AS net "
                "FROM ledger_transactions "
                "WHERE reference_type = 'CREDIT_NOTE' AND reference_id = ? "
                "GROUP BY ledger_id HAVING ABS(SUM(debit) - SUM(credit)) > 0.001",
                (cn_id,),
            ).fetchall()
            return {int(r["ledger_id"]): round(float(r["net"]), 2) for r in rows}
        finally:
            conn.close()

    def test_01_ui_defaults_columns_and_reasons(self):
        dlg = _CreditNoteEntryDialog()
        self.addCleanup(dlg.deleteLater)
        self.assertTrue(dlg.add_to_ledger_cb.isChecked())
        self.assertEqual(dlg._entry_bar.price_factor_combo.currentText(), "MRP")
        reasons = [dlg._entry_bar.reason_combo.itemText(i) for i in range(dlg._entry_bar.reason_combo.count())]
        for expected in ("Sales Return", "Damaged", "Expired"):
            self.assertIn(expected, reasons)
        headers = [dlg._table.horizontalHeaderItem(i).text() for i in range(dlg._table.columnCount())]
        self.assertEqual(
            headers,
            ["ItemName", "PackSize", "BatchNo", "Expiry", "Rate", "MRP",
             "Qty", "DiscAmt", "Amount", "Reason", "Factor", "Del"],
        )

    def test_02_rate_and_mrp_formulas_persist_and_reopen(self):
        dlg = _CreditNoteEntryDialog()
        self.addCleanup(dlg.deleteLater)
        dlg.customer_combo.set_selected_id(self.cust_mh)

        # Line 1: MRP factor (default) — Qty=5, MRP=120, Pack=10, Less=4.00 => 5*120/10 - 4 = 56.00
        dlg._entry_bar.item_combo.set_selected_id(self.item_id)
        app.processEvents()
        idx_good = dlg._entry_bar.batch_combo.findText("PW-GOOD")
        self.assertGreater(idx_good, 0)
        dlg._entry_bar.batch_combo.setCurrentIndex(idx_good)
        dlg._entry_bar.qty_edit.setText("5")
        dlg._entry_bar.less_edit.setText("4.00")
        dlg._entry_bar.reason_combo.setCurrentText("Sales Return")
        dlg._entry_bar.price_factor_combo.setCurrentText("MRP")
        with mock.patch.object(QMessageBox, "information"), mock.patch.object(QMessageBox, "warning"):
            dlg._on_add_item()

        # After add, entry bar clears & resets to MRP + Sales Return
        self.assertEqual(dlg._entry_bar.price_factor_combo.currentText(), "MRP")
        self.assertEqual(dlg._entry_bar.reason_combo.currentText(), "Sales Return")

        # Line 2: RATE factor — Qty=10, Rate=80, Pack=10, Less=5.00 => 10*80/10 - 5 = 75.00
        dlg._entry_bar.item_combo.set_selected_id(self.item_id)
        app.processEvents()
        dlg._entry_bar.batch_combo.setCurrentIndex(dlg._entry_bar.batch_combo.findText("PW-GOOD"))
        dlg._entry_bar.qty_edit.setText("10")
        dlg._entry_bar.less_edit.setText("5.00")
        dlg._entry_bar.reason_combo.setCurrentText("Sales Return")
        dlg._entry_bar.price_factor_combo.setCurrentText("RATE")
        with mock.patch.object(QMessageBox, "information"), mock.patch.object(QMessageBox, "warning"):
            dlg._on_add_item()

        self.assertAlmostEqual(dlg._item_rows[0].amount, 56.00, places=2)
        self.assertEqual(dlg._item_rows[0].price_factor, "MRP")
        self.assertAlmostEqual(dlg._item_rows[1].amount, 75.00, places=2)
        self.assertEqual(dlg._item_rows[1].price_factor, "RATE")
        self.assertEqual(dlg.total_items_val.text(), "2")
        self.assertEqual(dlg.total_amount_val.text(), "131.00")

        with mock.patch.object(QMessageBox, "information"), mock.patch.object(QMessageBox, "warning"):
            dlg._on_save()
        self.assertTrue(dlg.was_saved)

        saved = CreditNoteDAO.get_all()[0]
        items = CreditNoteDAO.get_items(saved["id"])
        self.assertEqual(items[0]["price_factor_mode"], "MRP")
        self.assertEqual(items[0]["price_factor"], 1.0)
        self.assertAlmostEqual(items[0]["amount"], 56.00, places=2)
        self.assertEqual(items[1]["price_factor_mode"], "RATE")
        self.assertEqual(items[1]["price_factor"], 0.0)
        self.assertAlmostEqual(items[1]["amount"], 75.00, places=2)

        # GST reversal @ 5% inclusive on 131.00: line1 56->53.33+1.34+1.33, line2 75->71.43+1.79+1.78
        self.assertAlmostEqual(saved["taxable_amount"], 124.76, places=2)
        self.assertAlmostEqual(saved["cgst_amount"], 3.13, places=2)
        self.assertAlmostEqual(saved["sgst_amount"], 3.11, places=2)
        self.assertAlmostEqual(saved["total_gst_amount"], 6.24, places=2)

        # Reopen -> shows EXACT same Factor and Amounts
        reopen = _CreditNoteEntryDialog(cn=saved)
        self.addCleanup(reopen.deleteLater)
        self.assertEqual(reopen._item_rows[0].price_factor, "MRP")
        self.assertEqual(reopen._item_rows[1].price_factor, "RATE")
        self.assertEqual(reopen._table.item(0, 10).text(), "MRP")
        self.assertEqual(reopen._table.item(1, 10).text(), "RATE")
        self.assertEqual(reopen.total_amount_val.text(), "131.00")
        self.assertTrue(reopen.add_to_ledger_cb.isChecked())
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    def test_03_ledger_checkbox_on_vs_off(self):
        # 1. Tick ON -> ledger posted (Sales Return Dr + Output CGST/SGST Dr, Customer Cr)
        before_stock = self._batch(self.batch_good)["stock_qty"]
        cn_on = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.cust_mh,
                "total_amount": 105.00,
                "add_to_ledger": True,
            },
            [{
                "item_id": self.item_id,
                "stock_batch_id": self.batch_good,
                "batch_no": "PW-GOOD",
                "expiry": self.good_exp,
                "pack_size": "10",
                "rate": 80.0,
                "mrp": 120.0,
                "return_qty": 10.0,
                "less_amount": 15.0,
                "amount": 105.00,
                "return_reason": "Sales Return",
                "price_factor_mode": "MRP",
            }],
        )
        self.assertEqual(self._batch(self.batch_good)["stock_qty"], before_stock + 10.0)
        nets_on = self._ledger_nets(cn_on)
        self.assertEqual(nets_on[int(LedgerDAO.get_by_system_role(ROLE_SALES_RETURN)["id"])], 100.00)
        self.assertEqual(nets_on[int(LedgerDAO.get_by_system_role(ROLE_OUTPUT_CGST)["id"])], 2.50)
        self.assertEqual(nets_on[int(LedgerDAO.get_by_system_role(ROLE_OUTPUT_SGST)["id"])], 2.50)
        self.assertEqual(nets_on[int(CustomerDAO.get_ledger_id(self.cust_mh))], -105.00)

        # 2. Tick OFF -> stock & GST saved, ledger completely UNTOUCHED
        before_stock2 = self._batch(self.batch_good)["stock_qty"]
        cn_off = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.cust_mh,
                "total_amount": 105.00,
                "add_to_ledger": False,
            },
            [{
                "item_id": self.item_id,
                "stock_batch_id": self.batch_good,
                "batch_no": "PW-GOOD",
                "expiry": self.good_exp,
                "pack_size": "10",
                "rate": 80.0,
                "mrp": 120.0,
                "return_qty": 5.0,
                "less_amount": 0.0,
                "amount": 105.00,
                "return_reason": "Sales Return",
                "price_factor_mode": "MRP",
            }],
        )
        self.assertEqual(self._batch(self.batch_good)["stock_qty"], before_stock2 + 5.0)
        rec_off = CreditNoteDAO.get_by_id(cn_off)
        self.assertEqual(rec_off["added_to_ledger"], "N")
        self.assertEqual(rec_off["ledger_amount"], 0.0)
        self.assertEqual(rec_off["taxable_amount"], 100.00)
        self.assertEqual(rec_off["total_gst_amount"], 5.00)
        self.assertEqual(self._ledger_nets(cn_off), {})
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    def test_04_expired_and_damaged_quarantine_vs_sales_return(self):
        good_before = self._batch(self.batch_good)["stock_qty"]
        good_q_before = float(self._batch(self.batch_good).get("quarantine_qty") or 0.0)
        exp_before = self._batch(self.batch_exp)["stock_qty"]
        exp_q_before = float(self._batch(self.batch_exp).get("quarantine_qty") or 0.0)

        CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.cust_mh,
                "total_amount": 72.00,
                "add_to_ledger": True,
            },
            [
                {
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_good,
                    "batch_no": "PW-GOOD",
                    "expiry": self.good_exp,
                    "pack_size": "10",
                    "rate": 80.0,
                    "mrp": 120.0,
                    "return_qty": 2.0,
                    "less_amount": 0.0,
                    "amount": 24.00,
                    "return_reason": "Damaged",
                    "price_factor_mode": "MRP",
                },
                {
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_exp,
                    "batch_no": "PW-EXP",
                    "expiry": self.expired_exp,
                    "pack_size": "10",
                    "rate": 80.0,
                    "mrp": 120.0,
                    "return_qty": 4.0,
                    "less_amount": 0.0,
                    "amount": 48.00,
                    "return_reason": "Expired",
                    "price_factor_mode": "MRP",
                },
            ],
        )
        # Neither damaged nor expired entered sellable stock_qty
        self.assertEqual(self._batch(self.batch_good)["stock_qty"], good_before)
        self.assertEqual(float(self._batch(self.batch_good)["quarantine_qty"]), good_q_before + 2.0)
        self.assertEqual(self._batch(self.batch_exp)["stock_qty"], exp_before)
        self.assertEqual(float(self._batch(self.batch_exp)["quarantine_qty"]), exp_q_before + 4.0)

    def test_05_old_credit_note_opens_without_recalc_change(self):
        conn = get_connection()
        try:
            cn_id = conn.execute(
                """
                INSERT INTO credit_notes (
                    voucher_no, voucher_date, voucher_time, cn_date, cn_type,
                    customer_id, total_amount, ledger_amount, added_to_ledger,
                    taxable_amount, cgst_amount, sgst_amount, igst_amount, total_gst_amount
                ) VALUES ('CN-LEGACY-99', ?, '10:00 AM', ?, 'Customer', ?, 123.45, 0.0, 'N', 110.00, 6.73, 6.72, 0.0, 13.45)
                """,
                (self.today_str, self.today_str, self.cust_mh),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO credit_note_items (
                    credit_note_id, item_id, stock_batch_id, batch_no, expiry,
                    pack_size, rate, mrp, return_qty, less_amount, amount,
                    return_reason, price_factor
                ) VALUES (?, ?, ?, 'PW-GOOD', ?, '10', 80.0, 120.0, 5.0, 0.0, 123.45, 'MRP', 1.0)
                """,
                (cn_id, self.item_id, self.batch_good, self.good_exp),
            )
            conn.commit()
        finally:
            conn.close()

        # Even though item master GST is 5% (not 12%), opening MUST preserve stored 123.45 & 110/6.73/6.72/13.45
        old = CreditNoteDAO.get_by_id(cn_id)
        dlg = _CreditNoteEntryDialog(cn=old)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.total_amount_val.text(), "123.45")
        self.assertIn("Taxable: 110.00", dlg._gst_summary_label.text())
        self.assertIn("CGST: 6.73", dlg._gst_summary_label.text())
        self.assertIn("SGST: 6.72", dlg._gst_summary_label.text())
        self.assertFalse(dlg.add_to_ledger_cb.isChecked())
        self.assertEqual(dlg._item_rows[0].price_factor, "MRP")


if __name__ == "__main__":
    unittest.main(verbosity=2)
