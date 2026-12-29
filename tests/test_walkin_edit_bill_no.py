"""Focused tests for Problem 1: walk-in bill <-> named bill number transitions on edit.

Runs strictly against an isolated temporary SQLite database via ``PHARMACY_DB``.
``data/pharmacy.db`` is never opened or modified.

Covers:
1. Save walk-in (empty patient name) -> bill_no is "".
2. Edit walk-in and add a patient name -> gets next sequential bill_no (e.g. N).
3. Next new named bill -> gets N+1.
4. Edit named bill and remove patient name (empty or WALKIN) -> bill_no becomes "";
   sequence high-water mark ensures the cleared number is never reused.
5. Amounts, GST split, stock quantity, and active ledger Dr/Cr nets remain unchanged
   when assigning or clearing bill_no on edit (no duplicate active postings).
6. Edit named bill (keep or change name) -> preserves existing bill_no.
7. Re-naming a cleared walk-in bill -> receives a fresh sequential bill_no (not old cleared one).
8. UI SalesBillReviewDialog edit flow (offscreen): walk-in -> add name -> assigned N;
   named -> remove name -> cleared ""; named -> rename -> keeps N.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import QDate
from PySide6.QtWidgets import QApplication, QMessageBox

_app = QApplication.instance() or QApplication([])

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.accounting_posting import SOURCE_COUNTER_SALE
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO
from screens.counter_sale import CounterSalePage, SalesBillReviewDialog

TODAY = date.today().isoformat()


def _seq_num(bill_no: str) -> int:
    tail = bill_no.rsplit("-", 1)[-1]
    if "#" in tail:
        tail = tail.split("#", 1)[0]
    return int(tail)


class TestWalkinEditBillNo(unittest.TestCase):
    _DB_PATH: str = ""
    _previous_db: str | None = None

    @classmethod
    def setUpClass(cls):
        fd, cls._DB_PATH = tempfile.mkstemp(prefix="pharmacy_walkin_edit_bno_", suffix=".db")
        os.close(fd)
        cls._previous_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = cls._DB_PATH
        init_database()
        auth.ensure_auth_schema()
        financial_year.ensure_financial_year_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        auth.session.login("admin", "admin-pass-1")
        ensure_system_ledgers()

    @classmethod
    def tearDownClass(cls):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(cls._DB_PATH + suffix)
            except FileNotFoundError:
                pass
        if cls._previous_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = cls._previous_db

    def setUp(self):
        os.environ["PHARMACY_DB"] = self._DB_PATH
        conn = get_connection()
        try:
            for tbl in (
                "app_settings",
                "ledger_transactions",
                "sales_invoice_items",
                "sales_invoices",
                "purchase_invoice_items",
                "purchase_invoices",
                "stock_batches",
                "items",
                "customers",
                "doctors",
                "suppliers",
                "drugs",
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

        self._patches = [
            mock.patch.object(QMessageBox, "warning", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "information", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "critical", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

        self.company_id = CompanyDAO.insert("TestPharma", "TP")
        self.unit_id = UnitDAO.insert("Strip")
        self.supplier_id = SupplierDAO.insert("MainSupplier")
        self.walkin_customer_id = CustomerDAO.get_or_create_walkin()
        # 12% GST item for verifying GST split preservation on edit
        self.item_id = ItemDAO.insert(
            item_name="DOLO 650 TEST",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            mrp=112.0,
            tax_structure="GST 12%",
        )
        PurchaseDAO.insert_invoice(
            voucher_no="PV-WEDIT-1",
            voucher_date=TODAY,
            voucher_time="09:00",
            purchase_type="Cash",
            supplier_id=self.supplier_id,
            invoice_no="PINV-WEDIT-1",
            invoice_date=TODAY,
            invoice_net_amount=5000.0,
            bill_discount=0.0,
            due_date="",
            total_amount=5000.0,
            gst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=5000.0,
            round_off=0.0,
            net_amount=5000.0,
            remarks="",
            items=[{
                "item_id": self.item_id,
                "pack_size": "10",
                "pay_qty": 100.0,
                "free_qty": 0.0,
                "batch_no": "B-WEDIT-1",
                "expiry": "12/30",
                "rate": 50.0,
                "mrp": 112.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 5000.0,
                "purchase_rate": 50.0,
                "net_rate": 50.0,
                "pp": 50.0,
            }],
        )
        self.batch = StockDAO.get_stock_batches_for_item(self.item_id)[0]

    def _sale_items(self, qty: float = 10.0, amount: float = 112.0) -> list[dict]:
        return [{
            "item_id": self.item_id,
            "stock_batch_id": self.batch["id"],
            "pack_size": "10",
            "location": "",
            "batch_no": self.batch["batch_no"],
            "expiry": self.batch["expiry"],
            "mrp": 112.0,
            "sale_qty": qty,
            "discount_amount": 0.0,
            "amount": amount,
        }]

    def _insert_sale(self, *, bill_no, patient_name, amount: float = 112.0, qty: float = 10.0) -> int:
        return SalesDAO.insert_invoice(
            bill_no=bill_no,
            sale_date=TODAY,
            sale_time="10:30",
            sale_type="Cash",
            customer_id=self.walkin_customer_id,
            patient_name=patient_name,
            doctor_id=None,
            discount=0.0,
            paid_amount=amount,
            total_amount=amount,
            round_off=0.0,
            net_amount=amount,
            remarks="",
            items=self._sale_items(qty=qty, amount=amount),
        )

    def _update_sale(self, invoice_id: int, *, bill_no: str, patient_name: str, amount: float = 112.0, qty: float = 10.0) -> str:
        return SalesDAO.update_invoice(
            invoice_id=invoice_id,
            bill_no=bill_no,
            sale_date=TODAY,
            sale_time="10:30",
            sale_type="Cash",
            customer_id=self.walkin_customer_id,
            patient_name=patient_name,
            doctor_id=None,
            discount=0.0,
            paid_amount=amount,
            total_amount=amount,
            round_off=0.0,
            net_amount=amount,
            remarks="",
            items=self._sale_items(qty=qty, amount=amount),
        )

    def _ledger_nets(self, invoice_id: int) -> dict[int, float]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT ledger_id, ROUND(SUM(debit) - SUM(credit), 2) AS net
                FROM ledger_transactions
                WHERE reference_type = ? AND reference_id = ?
                GROUP BY ledger_id
                HAVING ABS(ROUND(SUM(debit) - SUM(credit), 2)) > 0.001
                """,
                (SOURCE_COUNTER_SALE, invoice_id),
            ).fetchall()
            return {int(r["ledger_id"]): float(r["net"]) for r in rows}
        finally:
            conn.close()

    def _stock_qty(self) -> float:
        return float(StockDAO.get_stock_batch_by_id(self.batch["id"])["stock_qty"])

    def _active_posting_count(self, invoice_id: int) -> int:
        conn = get_connection()
        try:
            # Reversal pairs cancel; verify net debits == net credits == bill net
            rows = conn.execute(
                """
                SELECT SUM(debit) AS dr, SUM(credit) AS cr
                FROM ledger_transactions
                WHERE reference_type = ? AND reference_id = ?
                """,
                (SOURCE_COUNTER_SALE, invoice_id),
            ).fetchone()
            self.assertAlmostEqual(float(rows["dr"] or 0.0), float(rows["cr"] or 0.0), places=2)
            # Count latest voucher rows (matching current invoice bill_no)
            inv = conn.execute("SELECT bill_no FROM sales_invoices WHERE id = ?", (invoice_id,)).fetchone()
            return int(conn.execute(
                """
                SELECT COUNT(*) FROM ledger_transactions
                WHERE reference_type = ? AND reference_id = ?
                  AND voucher_type = 'Counter Sale' AND voucher_no = ?
                """,
                (SOURCE_COUNTER_SALE, invoice_id, inv["bill_no"]),
            ).fetchone()[0])
        finally:
            conn.close()

    def test_01_walkin_save_has_blank_bill_no(self):
        inv_id = self._insert_sale(bill_no="", patient_name="")
        inv = SalesDAO.get_by_id(inv_id)
        self.assertEqual(inv["bill_no"], "")
        self.assertEqual(inv["patient_name"], "WALKIN")

        inv_id2 = self._insert_sale(bill_no=None, patient_name="WALKIN")
        inv2 = SalesDAO.get_by_id(inv_id2)
        self.assertEqual(inv2["bill_no"], "")
        self.assertEqual(inv2["patient_name"], "WALKIN")

    def test_02_edit_walkin_add_name_assigns_next_seq_and_following_gets_plus_one(self):
        # Seed a named bill so sequence starts at e.g. 2600
        fy = financial_year.get_active_financial_year()["name"]
        seed_no = f"{fy}-2599"
        self._insert_sale(bill_no=seed_no, patient_name="SEED PATIENT")
        self.assertEqual(SalesDAO.generate_next_bill_no(), f"{fy}-2600")

        # Save a walk-in bill -> blank bill_no
        walkin_id = self._insert_sale(bill_no="", patient_name="")
        before_inv = SalesDAO.get_by_id(walkin_id)
        before_stock = self._stock_qty()
        before_nets = self._ledger_nets(walkin_id)
        self.assertEqual(before_inv["bill_no"], "")

        # Edit walk-in bill to add patient name -> gets 2600
        assigned = self._update_sale(walkin_id, bill_no="", patient_name="RAHUL SHARMA")
        after_inv = SalesDAO.get_by_id(walkin_id)
        self.assertEqual(assigned, f"{fy}-2600")
        self.assertEqual(after_inv["bill_no"], f"{fy}-2600")
        self.assertEqual(after_inv["patient_name"], "RAHUL SHARMA")

        # Next new named bill gets 2601
        next_id = self._insert_sale(bill_no=None, patient_name="PRIYA PATIL")
        next_inv = SalesDAO.get_by_id(next_id)
        self.assertEqual(next_inv["bill_no"], f"{fy}-2601")

        # Amounts, GST split, stock, and ledger Dr/Cr nets unchanged for walkin_id
        for field in (
            "total_amount",
            "discount",
            "round_off",
            "net_amount",
            "paid_amount",
            "taxable_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "total_gst_amount",
        ):
            self.assertAlmostEqual(
                float(after_inv[field]),
                float(before_inv[field]),
                places=2,
                msg=f"Field {field} changed on walkin->named edit",
            )
        # Only 10 units were deducted for next_id after walkin_id edit
        self.assertAlmostEqual(self._stock_qty(), before_stock - 10.0, places=2)
        self.assertEqual(self._ledger_nets(walkin_id), before_nets)
        self.assertGreater(before_inv["total_gst_amount"], 0.0)
        self.assertGreater(len(before_nets), 0)
        self.assertEqual(self._active_posting_count(walkin_id), len(before_nets))

    def test_03_edit_named_remove_name_clears_bill_no_and_never_reuses_sequence(self):
        fy = financial_year.get_active_financial_year()["name"]
        inv_id = self._insert_sale(bill_no=f"{fy}-2600", patient_name="AMIT KUMAR")
        before_inv = SalesDAO.get_by_id(inv_id)
        before_nets = self._ledger_nets(inv_id)
        before_stock = self._stock_qty()

        # Remove patient name back to walk-in (empty)
        cleared = self._update_sale(inv_id, bill_no=f"{fy}-2600", patient_name="")
        after_inv = SalesDAO.get_by_id(inv_id)
        self.assertEqual(cleared, "")
        self.assertEqual(after_inv["bill_no"], "")
        self.assertEqual(after_inv["patient_name"], "WALKIN")

        # Amounts, GST, stock, and ledger Dr/Cr remain unchanged
        for field in (
            "total_amount",
            "net_amount",
            "taxable_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "total_gst_amount",
        ):
            self.assertAlmostEqual(float(after_inv[field]), float(before_inv[field]), places=2)
        self.assertAlmostEqual(self._stock_qty(), before_stock, places=2)
        self.assertEqual(self._ledger_nets(inv_id), before_nets)

        # Next new named bill MUST NOT reuse 2600 -> gets 2601
        self.assertEqual(SalesDAO.generate_next_bill_no(), f"{fy}-2601")
        new_id = self._insert_sale(bill_no=None, patient_name="NEW PATIENT")
        self.assertEqual(SalesDAO.get_by_id(new_id)["bill_no"], f"{fy}-2601")

        # Re-adding a name to the cleared bill assigns 2602 (never reuses 2600)
        reassigned = self._update_sale(inv_id, bill_no="", patient_name="AMIT RETURNED")
        self.assertEqual(reassigned, f"{fy}-2602")
        self.assertEqual(SalesDAO.get_by_id(inv_id)["bill_no"], f"{fy}-2602")

        # Removing name via literal "WALKIN" also clears and advances HWM to 2602
        cleared_again = self._update_sale(inv_id, bill_no=reassigned, patient_name="WALKIN")
        self.assertEqual(cleared_again, "")
        self.assertEqual(SalesDAO.get_by_id(inv_id)["bill_no"], "")
        self.assertEqual(SalesDAO.generate_next_bill_no(), f"{fy}-2603")

    def test_04_edit_named_bill_keep_or_change_name_preserves_bill_no(self):
        fy = financial_year.get_active_financial_year()["name"]
        orig_bno = f"{fy}-2600"
        inv_id = self._insert_sale(bill_no=orig_bno, patient_name="SITA DEVI")

        # Keep same name
        res1 = self._update_sale(inv_id, bill_no=orig_bno, patient_name="SITA DEVI")
        self.assertEqual(res1, orig_bno)
        self.assertEqual(SalesDAO.get_by_id(inv_id)["bill_no"], orig_bno)

        # Change to another real name
        res2 = self._update_sale(inv_id, bill_no=orig_bno, patient_name="SITA SHARMA")
        self.assertEqual(res2, orig_bno)
        self.assertEqual(SalesDAO.get_by_id(inv_id)["bill_no"], orig_bno)
        self.assertEqual(SalesDAO.get_by_id(inv_id)["patient_name"], "SITA SHARMA")

        # Sequence did not advance
        self.assertEqual(SalesDAO.generate_next_bill_no(), f"{fy}-2601")

    def test_05_ui_edit_dialog_walkin_to_named_to_walkin_flow(self):
        fy = financial_year.get_active_financial_year()["name"]
        self._insert_sale(bill_no=f"{fy}-2599", patient_name="BASE BILL")
        walkin_id = self._insert_sale(bill_no="", patient_name="")
        before_nets = self._ledger_nets(walkin_id)
        before_inv = SalesDAO.get_by_id(walkin_id)
        before_stock = self._stock_qty()

        page = CounterSalePage()
        page.show()
        y, m, d = (int(x) for x in TODAY.split("-"))
        page._hist_date.setDate(QDate(y, m, d))
        page._refresh_history()
        _app.processEvents()

        # Select the walk-in bill in history and open Edit Sales Bill dialog
        walkin_row = -1
        for r in range(page._hist_table.rowCount()):
            cell = page._hist_table.item(r, 0)
            if cell and cell.data(0x0100) == walkin_id:
                walkin_row = r
                break
        self.assertGreaterEqual(walkin_row, 0)
        page._hist_table.selectRow(walkin_row)

        dlg = page._on_edit()
        self.assertIsInstance(dlg, SalesBillReviewDialog)
        self.assertEqual(dlg._panel.bill_no_edit.text(), "")
        dlg._panel.patient_name_edit.setText("SUNITA RAO")
        _app.processEvents()
        dlg._final_save_btn.click()
        _app.processEvents()
        self.assertTrue(dlg._panel.was_saved)

        after_named = SalesDAO.get_by_id(walkin_id)
        self.assertEqual(after_named["bill_no"], f"{fy}-2600")
        self.assertEqual(after_named["patient_name"], "SUNITA RAO")
        self.assertAlmostEqual(after_named["taxable_amount"], before_inv["taxable_amount"], places=2)
        self.assertAlmostEqual(after_named["cgst_amount"], before_inv["cgst_amount"], places=2)
        self.assertAlmostEqual(after_named["sgst_amount"], before_inv["sgst_amount"], places=2)
        self.assertAlmostEqual(after_named["net_amount"], before_inv["net_amount"], places=2)
        self.assertAlmostEqual(self._stock_qty(), before_stock, places=2)
        self.assertEqual(self._ledger_nets(walkin_id), before_nets)

        # Next new named bill gets 2601
        next_id = self._insert_sale(bill_no=None, patient_name="FOLLOWING BILL")
        self.assertEqual(SalesDAO.get_by_id(next_id)["bill_no"], f"{fy}-2601")

        # Edit the now-named bill in UI dialog and rename -> keeps 2600
        dlg2 = SalesBillReviewDialog(
            page._sale_panel,
            page,
            invoice=SalesDAO.get_by_id(walkin_id),
        )
        dlg2._panel.patient_name_edit.setText("SUNITA RAO EDITED")
        _app.processEvents()
        dlg2._final_save_btn.click()
        _app.processEvents()
        self.assertEqual(SalesDAO.get_by_id(walkin_id)["bill_no"], f"{fy}-2600")

        # Edit the now-named bill in UI dialog and clear name -> clears to "" and keeps 2600 retired
        dlg3 = SalesBillReviewDialog(
            page._sale_panel,
            page,
            invoice=SalesDAO.get_by_id(walkin_id),
        )
        dlg3._panel.patient_name_edit.setText("")
        _app.processEvents()
        self.assertEqual(dlg3._panel.bill_no_edit.text(), "")
        dlg3._final_save_btn.click()
        _app.processEvents()
        cleared = SalesDAO.get_by_id(walkin_id)
        self.assertEqual(cleared["bill_no"], "")
        self.assertEqual(cleared["patient_name"], "WALKIN")
        self.assertEqual(_seq_num(SalesDAO.generate_next_bill_no()), 2602)

        page.close()


if __name__ == "__main__":
    unittest.main()
