"""Focused regression tests for POINT 3 — Purchase Entry PP% No Guess.

Verifies:
1. PP% formula is ALWAYS exact: (MRP - PurRate) / PurRate * 100 rounded to 2 dp (ROUND_HALF_UP).
   - MRP=150, PurRate=100 -> 50.0 ("50")
   - MRP=120, PurRate=100 -> 20.0 ("20")
   - MRP=125.09, PurRate=100 -> 25.09 ("25.09") — no snapping to 25
   - MRP=100, PurRate=100 -> 0.0 ("0")
   - MRP=0, PurRate=100 -> -100.0 ("-100")
2. When PurRate is 0, negative, empty, None, or invalid:
   - Stored PP% is 0.0 and displayed PP% is blank "" (NEVER 25).
3. Fresh Purchase Entry dialog open has no default 25 PP%.
4. Reopening / editing a persisted invoice recomputes PP% from MRP & PurRate
   and ignores stale DB pp=25.0 guesses.
5. Billing amount, GST, discount, stock, purchase_rate, and net_rate are unchanged.
6. Static check proves no hardcoded 25 / 25.0 PP% fallback remains in screens/purchase_invoice.py.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TMP_DIR = tempfile.mkdtemp(prefix="pms_pp_no_guess_")
_TMP_DB = os.path.join(_TMP_DIR, "pp_test.db")
os.environ["PHARMACY_DB"] = _TMP_DB

from database.connection import get_connection, init_database
from database.supplier_dao import SupplierDAO
from database.item_dao import ItemDAO
from database.unit_dao import UnitDAO
from database.company_dao import CompanyDAO
from database.purchase_dao import PurchaseDAO
from database.stock_dao import StockDAO
from database import auth, financial_year
from database.account_roles import ensure_system_ledgers

from PySide6.QtWidgets import QApplication
from screens.purchase_invoice import (
    _InvoiceDialog,
    _InvoiceItemRow,
    _calc_pp_percent,
    _format_pp_display,
)


class TestPPPercentNoGuess(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["PHARMACY_DB"] = _TMP_DB
        init_database()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        auth.session.login("admin", "admin-pass-1")
        ensure_system_ledgers()
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        os.environ["PHARMACY_DB"] = _TMP_DB
        conn = get_connection()
        try:
            for tbl in (
                "ledger_transactions",
                "purchase_invoice_items",
                "purchase_invoices",
                "stock_batches",
                "items",
                "suppliers",
                "units",
                "companies",
            ):
                try:
                    conn.execute(f"DELETE FROM {tbl}")
                except Exception:
                    pass
            conn.commit()
        finally:
            conn.close()

        ensure_system_ledgers()
        financial_year.ensure_default_financial_year()

        self.unit_id = UnitDAO.insert("Nos")
        self.company_id = CompanyDAO.insert("TestCo", "TC")
        self.supplier_id = SupplierDAO.insert("TEST SUPPLIER")
        self.item_id = ItemDAO.insert(
            item_name="PP TEST TABLET",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            rate=100.0,
            mrp=150.0,
            tax_structure="",
        )
        self.item_gst_id = ItemDAO.insert(
            item_name="PP GST TABLET",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            rate=100.0,
            mrp=150.0,
            tax_structure="GST @ 12%",
        )

    def _pump(self):
        self._app.processEvents()

    def _add_row_via_ui(
        self,
        dlg: _InvoiceDialog,
        *,
        item_id: int,
        pay_qty: str,
        free_qty: str,
        batch: str,
        expiry: str,
        rate: str,
        mrp: str,
        discount: str = "0",
        gst: str = "0",
    ):
        bar = dlg._entry_bar
        bar.item_combo.set_selected_id(item_id)
        self._pump()
        bar.pay_qty_edit.setText(pay_qty)
        bar.free_qty_edit.setText(free_qty)
        bar.batch_edit.setText(batch)
        bar.expiry_edit.setText(expiry)
        bar.rate_edit.setText(rate)
        bar.mrp_edit.setText(mrp)
        bar.discount_edit.setText(discount)
        bar.gst_edit.setText(gst)
        dlg._on_add_item()
        self._pump()

    # ------------------------------------------------------------------
    # Unit tests for helpers
    # ------------------------------------------------------------------
    def test_01_helper_exact_formula_cases(self):
        self.assertEqual(_calc_pp_percent(150, 100), 50.0)
        self.assertEqual(_format_pp_display(50.0, 100), "50")

        self.assertEqual(_calc_pp_percent(120, 100), 20.0)
        self.assertEqual(_format_pp_display(20.0, 100), "20")

        # Must NOT snap values near 25 or near integers
        self.assertEqual(_calc_pp_percent(125.09, 100), 25.09)
        self.assertEqual(_format_pp_display(25.09, 100), "25.09")
        self.assertEqual(_calc_pp_percent(120.04, 100), 20.04)
        self.assertEqual(_format_pp_display(20.04, 100), "20.04")

        # MRP == PurRate -> 0.0 displayed as "0"
        self.assertEqual(_calc_pp_percent(100, 100), 0.0)
        self.assertEqual(_format_pp_display(0.0, 100), "0")

        # MRP == 0 with PurRate > 0 -> exact formula gives -100.0 ("-100")
        self.assertEqual(_calc_pp_percent(0, 100), -100.0)
        self.assertEqual(_format_pp_display(-100.0, 100), "-100")

        # Invalid / zero / negative PurRate -> stored 0.0, displayed ""
        for mrp in (100, 0, None, ""):
            for bad_pr in (0, 0.0, -10, None, "", "bad", float("nan"), float("inf")):
                pp = _calc_pp_percent(mrp, bad_pr)
                self.assertEqual(pp, 0.0, f"mrp={mrp!r}, pr={bad_pr!r}")
                self.assertEqual(_format_pp_display(pp, bad_pr), "", f"mrp={mrp!r}, pr={bad_pr!r}")
                # Even if a stale 25.0 value were passed, display must still be blank when PurRate <= 0
                self.assertEqual(_format_pp_display(25.0, bad_pr), "", f"stale 25 mrp={mrp!r}, pr={bad_pr!r}")

    # ------------------------------------------------------------------
    # UI entry tests
    # ------------------------------------------------------------------
    def test_02_fresh_dialog_has_no_25_default(self):
        dlg = _InvoiceDialog()
        self._pump()
        self.assertEqual(dlg._table.rowCount(), 0)
        self.assertEqual(len(dlg._item_rows), 0)
        # Ensure no QLineEdit/QLabel inside the entry bar is pre-filled with "25"
        from PySide6.QtWidgets import QLineEdit
        for edit in dlg._entry_bar.findChildren(QLineEdit):
            self.assertNotEqual(edit.text().strip(), "25")
            self.assertNotEqual(edit.text().strip(), "25.0")
        dlg.close()

    def test_03_ui_entry_formula_and_zero_purrate_blank(self):
        dlg = _InvoiceDialog()

        # Row 0: MRP=150, PurRate=100 -> PP% = 50.0 ("50")
        self._add_row_via_ui(
            dlg, item_id=self.item_id, pay_qty="10", free_qty="0",
            batch="B-50", expiry="31-12-2029", rate="100.00", mrp="150.00",
        )
        # Row 1: MRP=120, PurRate=100 -> PP% = 20.0 ("20")
        self._add_row_via_ui(
            dlg, item_id=self.item_id, pay_qty="5", free_qty="0",
            batch="B-20", expiry="31-12-2029", rate="100.00", mrp="120.00",
        )
        # Row 2: MRP=100, PurRate=0 -> PP% stored 0.0, displayed ""
        self._add_row_via_ui(
            dlg, item_id=self.item_id, pay_qty="4", free_qty="0",
            batch="B-ZERO-1", expiry="31-12-2029", rate="0.00", mrp="100.00",
        )
        # Row 3: MRP=0, PurRate=0 -> PP% stored 0.0, displayed ""
        self._add_row_via_ui(
            dlg, item_id=self.item_id, pay_qty="2", free_qty="0",
            batch="B-ZERO-2", expiry="31-12-2029", rate="0.00", mrp="0.00",
        )
        # Row 4: MRP=0, PurRate=100 -> PP% = -100.0 ("-100")
        self._add_row_via_ui(
            dlg, item_id=self.item_id, pay_qty="1", free_qty="0",
            batch="B-MRP0", expiry="31-12-2029", rate="100.00", mrp="0.00",
        )

        self.assertEqual(dlg._item_rows[0].pp, 50.0)
        self.assertEqual(dlg._table.item(0, 15).text(), "50")

        self.assertEqual(dlg._item_rows[1].pp, 20.0)
        self.assertEqual(dlg._table.item(1, 15).text(), "20")

        self.assertEqual(dlg._item_rows[2].purchase_rate, 0.0)
        self.assertEqual(dlg._item_rows[2].pp, 0.0)
        self.assertEqual(dlg._table.item(2, 15).text(), "")

        self.assertEqual(dlg._item_rows[3].purchase_rate, 0.0)
        self.assertEqual(dlg._item_rows[3].pp, 0.0)
        self.assertEqual(dlg._table.item(3, 15).text(), "")

        self.assertEqual(dlg._item_rows[4].pp, -100.0)
        self.assertEqual(dlg._table.item(4, 15).text(), "-100")

        # Never 25 on any row
        for idx in range(5):
            self.assertNotEqual(dlg._table.item(idx, 15).text(), "25")

        dlg.close()

    def test_04_reopen_edit_dialog_ignores_stale_db_25_guess(self):
        inv_id = PurchaseDAO.insert_invoice(
            voucher_no="PV-PP-01",
            voucher_date="2026-10-21",
            voucher_time="10:00",
            purchase_type="Credit",
            supplier_id=self.supplier_id,
            invoice_no="INV-PP-01",
            invoice_date="2026-10-21",
            invoice_net_amount=2000.0,
            bill_discount=0.0,
            due_date="2026-11-21",
            total_amount=2000.0,
            gst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=2000.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_id, "pack_size": "10",
                    "pay_qty": 10.0, "free_qty": 0.0,
                    "batch_no": "B-STALE-50", "expiry": "2029-12-31",
                    "rate": 100.0, "mrp": 150.0, "discount": 0.0,
                    "gst_percent": 0.0, "gst_amount": 0.0, "amount": 1000.0,
                    "purchase_rate": 100.0, "net_rate": 100.0, "pp": 25.0,
                },
                {
                    "item_id": self.item_id, "pack_size": "10",
                    "pay_qty": 5.0, "free_qty": 0.0,
                    "batch_no": "B-STALE-0", "expiry": "2029-12-31",
                    "rate": 0.0, "mrp": 100.0, "discount": 0.0,
                    "gst_percent": 0.0, "gst_amount": 0.0, "amount": 0.0,
                    "purchase_rate": 0.0, "net_rate": 0.0, "pp": 25.0,
                },
                {
                    "item_id": self.item_id, "pack_size": "10",
                    "pay_qty": 10.0, "free_qty": 0.0,
                    "batch_no": "B-STALE-MRP0", "expiry": "2029-12-31",
                    "rate": 100.0, "mrp": 0.0, "discount": 0.0,
                    "gst_percent": 0.0, "gst_amount": 0.0, "amount": 1000.0,
                    "purchase_rate": 100.0, "net_rate": 100.0, "pp": 25.0,
                },
            ],
        )

        inv = PurchaseDAO.get_by_id(inv_id)
        dlg = _InvoiceDialog(invoice=inv)
        self._pump()

        self.assertEqual(dlg._item_rows[0].pp, 50.0)
        self.assertEqual(dlg._table.item(0, 15).text(), "50")

        self.assertEqual(dlg._item_rows[1].pp, 0.0)
        self.assertEqual(dlg._table.item(1, 15).text(), "")

        self.assertEqual(dlg._item_rows[2].pp, -100.0)
        self.assertEqual(dlg._table.item(2, 15).text(), "-100")
        dlg.close()

    def test_05_billing_gst_discount_stock_and_net_rate_unchanged(self):
        dlg = _InvoiceDialog()

        # Known PurRate with discount, GST, and free qty
        self._add_row_via_ui(
            dlg, item_id=self.item_gst_id, pay_qty="10", free_qty="2",
            batch="B-CALC", expiry="31-12-2029", rate="100.00", mrp="150.00",
            discount="10", gst="12",
        )
        # Zero PurRate line (free sample style)
        self._add_row_via_ui(
            dlg, item_id=self.item_id, pay_qty="3", free_qty="1",
            batch="B-FREE", expiry="31-12-2029", rate="0.00", mrp="100.00",
            discount="0", gst="0",
        )

        r0 = dlg._item_rows[0]
        # Gross = 1000, Disc 10% = 100 -> Amount = 900.00
        self.assertEqual(r0.amount, 900.00)
        # GST 12% on 900 = 108.00
        self.assertEqual(r0.gst_amount, 108.00)
        # Total = 1008.00; PurRate = 1008 / 10 = 100.80; NetRate = 1008 / 12 = 84.00
        self.assertEqual(r0.purchase_rate, 100.80)
        self.assertEqual(r0.net_rate, 84.00)
        # PP% = (150 - 100.80) / 100.80 * 100 = 48.81
        self.assertEqual(r0.pp, 48.81)
        self.assertEqual(dlg._table.item(0, 15).text(), "48.81")

        r1 = dlg._item_rows[1]
        self.assertEqual(r1.amount, 0.00)
        self.assertEqual(r1.gst_amount, 0.00)
        self.assertEqual(r1.purchase_rate, 0.00)
        self.assertEqual(r1.net_rate, 0.00)
        self.assertEqual(r1.pp, 0.00)
        self.assertEqual(dlg._table.item(1, 15).text(), "")

        # Totals unchanged
        self.assertEqual(dlg.total_amount_label.text(), "900.00")
        self.assertEqual(dlg.gst_label.text(), "108.00")
        self.assertEqual(dlg.net_amt_label.text(), "1008.00")

        # Save via DAO and verify stock batches (loose units = (pay + free) * pack)
        inv_id = PurchaseDAO.insert_invoice(
            voucher_no="PV-PP-02",
            voucher_date="2026-10-21",
            voucher_time="11:00",
            purchase_type="Credit",
            supplier_id=self.supplier_id,
            invoice_no="INV-PP-02",
            invoice_date="2026-10-21",
            invoice_net_amount=1008.0,
            bill_discount=0.0,
            due_date="2026-11-21",
            total_amount=900.0,
            gst_amount=108.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=1008.0,
            remarks="",
            items=[r.to_dict() for r in dlg._item_rows],
        )
        self.assertGreater(inv_id, 0)

        batches_gst = StockDAO.get_stock_batches_for_item(self.item_gst_id, include_zero_stock=True)
        self.assertEqual(len(batches_gst), 1)
        self.assertEqual(batches_gst[0]["stock_qty"], 120.0)  # (10 + 2) * 10
        self.assertEqual(batches_gst[0]["net_rate"], 84.00)

        batches_free = StockDAO.get_stock_batches_for_item(self.item_id, include_zero_stock=True)
        self.assertEqual(len(batches_free), 1)
        self.assertEqual(batches_free[0]["stock_qty"], 40.0)  # (3 + 1) * 10
        self.assertEqual(batches_free[0]["net_rate"], 0.00)

        # Verify stored pp values in DB
        saved_items = PurchaseDAO.get_invoice_items(inv_id)
        by_batch = {it["batch_no"]: it for it in saved_items}
        self.assertEqual(by_batch["B-CALC"]["pp"], 48.81)
        self.assertEqual(by_batch["B-FREE"]["pp"], 0.0)

        dlg.close()

    def test_06_recalculate_all_items_updates_pp_and_clears_when_zero(self):
        dlg = _InvoiceDialog()
        self._add_row_via_ui(
            dlg, item_id=self.item_id, pay_qty="10", free_qty="0",
            batch="B-RECALC", expiry="31-12-2029", rate="100.00", mrp="150.00",
        )
        self.assertEqual(dlg._item_rows[0].pp, 50.0)

        # Force rate to 0 and recalculate -> must clear pp to 0.0 / "" (never keep 50 or 25)
        dlg._item_rows[0].rate = 0.0
        dlg._recalculate_all_row_gst()
        self._pump()
        self.assertEqual(dlg._item_rows[0].purchase_rate, 0.0)
        self.assertEqual(dlg._item_rows[0].pp, 0.0)
        self.assertEqual(dlg._table.item(0, 15).text(), "")

        # Restore rate to 100 and set MRP to 120 -> PP% = 20.0 ("20")
        dlg._item_rows[0].rate = 100.0
        dlg._item_rows[0].mrp = 120.0
        dlg._recalculate_all_row_gst()
        self._pump()
        self.assertEqual(dlg._item_rows[0].pp, 20.0)
        self.assertEqual(dlg._table.item(0, 15).text(), "20")
        dlg.close()

    def test_07_no_hardcoded_25_pp_fallback_in_purchase_invoice(self):
        path = os.path.join(ROOT, "screens", "purchase_invoice.py")
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()

        # No `pp = 25`, `else 25.0`, `calc_pp - 25.0`, or `25.0` anywhere in PP context
        self.assertIsNone(re.search(r"pp\s*=\s*25(?:\.0)?\b", src))
        self.assertIsNone(re.search(r"else\s+25(?:\.0)?\b", src))
        self.assertIsNone(re.search(r"calc_pp\s*-\s*25(?:\.0)?\b", src))
        self.assertIsNone(re.search(r"-\s*25(?:\.0)?\)\s*<\s*0\.1", src))

        # No `25.0` PP fallback in database/purchase_dao.py either
        dao_path = os.path.join(ROOT, "database", "purchase_dao.py")
        with open(dao_path, "r", encoding="utf-8") as f:
            dao_src = f.read()
        self.assertIsNone(re.search(r"pp[^\n]{0,30}\b25(?:\.0)?\b", dao_src))


if __name__ == "__main__":
    unittest.main(verbosity=2)
