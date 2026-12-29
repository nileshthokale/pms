"""Tests for Part-2 Item 7: Printer Offline Safe Save + DUPLICATE Reprint Stamp.

Covers:
1. Schema migration: sales_invoices carries print_count (DEFAULT 0) and
   last_printed_at (DEFAULT ''). Existing rows migrate cleanly with 0 / ''.
2. Simulated printer offline (ReceiptPrintError / OSError) during Save & Print:
   - Bill IS saved in DB FIRST (single row, stock deducted once, bill_no preserved)
   - Never rolls back or forces re-billing
   - UI displays "Bill saved, print failed — Reprint" with a Reprint button
3. Clicking Reprint reprints the SAME invoice_id (no 2nd invoice created, stock
   unchanged) and stamps PDF/preview/painter output with DUPLICATE.
4. First successful print has NO DUPLICATE stamp (print_count == 1,
   last_printed_at populated); 2nd print automatically has DUPLICATE stamp
   (print_count == 2).
5. DUPLICATE stamp works cleanly with BOTH Regular GST Sales Bill AND
   Composition Bill of Supply (within A6 bounds, no overlap, GST/Bill of Supply
   headers & dynamic footer shop name preserved).
6. Old bills (prior date) reprinted from Counter Sale / History are stamped
   DUPLICATE even if print_count == 0.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication, QMessageBox

_app = QApplication.instance() or QApplication([])

from database import auth, financial_year
from database import duplicate_a6_cash_memo as memo_a6
from database import pharmacy_a6_receipt as a6
from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.counter_sale_a6_bill import (
    CounterSaleBillA6PreviewDialog,
    generate_counter_sale_pdf,
    paginate_counter_sale_bill,
    print_counter_sale_bill,
)
from database.customer_dao import CustomerDAO
from database.item_dao import ItemDAO
from database.pharmacy_a6_receipt import ReceiptPrintError
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO, is_bill_reprint, record_bill_printed
from database.settings_dao import SettingsDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO
from screens.counter_sale import CounterSalePage, _BillItemRow, print_saved_bill_safely


class TestPrinterOfflineSafeAndDuplicateStamp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fd, cls._db_path = tempfile.mkstemp(prefix="pharmacy_printsafe_", suffix=".db")
        os.close(fd)
        cls._prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = cls._db_path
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
                os.remove(cls._db_path + suffix)
            except FileNotFoundError:
                pass
        if cls._prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = cls._prev_db

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        conn = get_connection()
        try:
            for table in (
                "ledger_transactions", "sales_invoice_items", "sales_invoices",
                "purchase_invoice_items", "purchase_invoices", "stock_batches",
                "hold_bill_items", "hold_bills", "items", "customers",
                "doctors", "suppliers", "drugs", "units", "companies",
            ):
                try:
                    conn.execute(f"DELETE FROM {table}")
                except Exception:
                    pass
            conn.commit()
        finally:
            conn.close()

        SettingsDAO.save_shop_profile({
            "shop_name": "TEST CARE PHARMACY",
            "shop_address": "MAIN ROAD, PUNE",
            "shop_jurisdiction": "PUNE",
            "shop_licence": "20-MH-PUN-12345",
            "shop_gstin": "27ABCDE1234F1Z5",
            "shop_state": "MAHARASHTRA",
            "shop_state_code": "27",
        })
        SettingsDAO.set_gst_mode("REGULAR", user_name="admin")

        self.company_id = CompanyDAO.insert("PrintSafe Pharma", "PSP")
        self.unit_id = UnitDAO.insert("Strip")
        self.supplier_id = SupplierDAO.insert("PrintSafe Supplier")
        self.item_id = ItemDAO.insert(
            item_name="PRINTSAFE PARACETAMOL 500",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="12",
            mrp=112.0,
        )
        PurchaseDAO.insert_invoice(
            voucher_no="PV-PS-1",
            voucher_date="2026-10-01",
            voucher_time="09:00",
            purchase_type="Cash",
            supplier_id=self.supplier_id,
            invoice_no="PINV-PS-1",
            invoice_date="2026-10-01",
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
                "batch_no": "PS-BATCH-1",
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

    def tearDown(self):
        self.tmp_dir.cleanup()

    def _row(self, qty: float = 2.0):
        amt = round(qty * 112.0, 2)
        return _BillItemRow(
            item_id=self.item_id,
            item_name="PRINTSAFE PARACETAMOL 500",
            stock_batch_id=self.batch["id"],
            pack_size="10",
            location="",
            batch_no=self.batch["batch_no"],
            expiry=self.batch["expiry"],
            mrp=112.0,
            sale_qty=qty,
            discount_amount=0.0,
            amount=amt,
        )

    def _insert_sale(self, *, patient: str = "RAHUL PATIL", sale_date: str = "2026-10-24", qty: float = 2.0, is_composition: bool = False) -> int:
        amt = round(qty * 112.0, 2)
        return SalesDAO.insert_invoice(
            bill_no=None,
            sale_date=sale_date,
            sale_time="10:30",
            sale_type="Cash",
            customer_id=None,
            patient_name=patient,
            doctor_id=None,
            discount=0.0,
            paid_amount=amt,
            total_amount=amt,
            round_off=0.0,
            net_amount=amt,
            remarks="",
            is_composition=is_composition,
            items=[{
                "item_id": self.item_id,
                "stock_batch_id": self.batch["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": self.batch["batch_no"],
                "expiry": self.batch["expiry"],
                "mrp": 112.0,
                "sale_qty": qty,
                "discount_amount": 0.0,
                "amount": amt,
            }],
        )

    def _count_invoices(self) -> int:
        conn = get_connection()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM sales_invoices").fetchone()[0])
        finally:
            conn.close()

    def _batch_stock(self) -> float:
        conn = get_connection()
        try:
            return float(
                conn.execute(
                    "SELECT stock_qty FROM stock_batches WHERE id = ?",
                    (self.batch["id"],),
                ).fetchone()[0]
            )
        finally:
            conn.close()

    def test_01_schema_columns_and_migration_defaults(self):
        conn = get_connection()
        try:
            cols = {
                row[1]: row for row in conn.execute("PRAGMA table_info(sales_invoices)").fetchall()
            }
        finally:
            conn.close()
        self.assertIn("print_count", cols)
        self.assertIn("last_printed_at", cols)

        # Simulate an older DB table missing print_count / last_printed_at
        old_db = os.path.join(self.tmp_dir.name, "old_schema.db")
        prev_db = os.environ.get("PHARMACY_DB")
        try:
            raw = sqlite3.connect(old_db)
            raw.execute(
                """
                CREATE TABLE sales_invoices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bill_no TEXT NOT NULL DEFAULT '',
                    sale_date TEXT NOT NULL,
                    sale_time TEXT DEFAULT '',
                    sale_type TEXT DEFAULT 'Cash',
                    customer_id INTEGER,
                    patient_name TEXT DEFAULT '',
                    doctor_id INTEGER,
                    discount REAL DEFAULT 0.0,
                    paid_amount REAL DEFAULT 0.0,
                    total_amount REAL DEFAULT 0.0,
                    round_off REAL DEFAULT 0.0,
                    net_amount REAL DEFAULT 0.0,
                    remarks TEXT DEFAULT ''
                )
                """
            )
            raw.execute(
                "INSERT INTO sales_invoices (bill_no, sale_date, net_amount) VALUES ('2025-2026-10', '2025-05-01', 250.0)"
            )
            raw.commit()
            raw.close()

            os.environ["PHARMACY_DB"] = old_db
            init_database()

            chk = get_connection()
            try:
                row = chk.execute(
                    "SELECT print_count, last_printed_at FROM sales_invoices WHERE bill_no = '2025-2026-10'"
                ).fetchone()
                self.assertEqual(row["print_count"], 0)
                self.assertEqual(row["last_printed_at"], "")
            finally:
                chk.close()
        finally:
            if prev_db is None:
                os.environ.pop("PHARMACY_DB", None)
            else:
                os.environ["PHARMACY_DB"] = prev_db

    def test_02_save_and_print_offline_receipt_print_error_keeps_bill_and_reprints_duplicate(self):
        walkin_id = CustomerDAO.get_or_create_walkin()
        page = CounterSalePage()
        page.show()
        _app.processEvents()
        try:
            panel = page._sale_panel
            walkin_idx = panel.customer_combo.findData(walkin_id)
            if walkin_idx >= 0:
                panel.customer_combo.setCurrentIndex(walkin_idx)
            panel.patient_name_edit.setText("OFFLINE PRINTER PATIENT")
            panel._item_rows.append(self._row(qty=2.0))
            panel.paid_edit.setText("224.00")
            panel._recalc_totals()

            dialog = panel._open_review_dialog()
            _app.processEvents()
            self.assertIsNotNone(dialog._final_save_print_btn)

            print_calls: list[tuple[int, bool | None]] = []
            shown_dialogs: list[dict] = []

            def fake_print(invoice_id, parent=None, show_dialog=True, *, is_duplicate=None):
                print_calls.append((invoice_id, is_duplicate))
                if len(print_calls) == 1:
                    raise ReceiptPrintError("Printer offline / default printer not found")
                # 2nd call (from clicking Reprint button) succeeds and records print
                SalesDAO.record_bill_printed(invoice_id)
                return True

            class FakeMsgBox:
                Warning = QMessageBox.Warning
                AcceptRole = QMessageBox.AcceptRole
                RejectRole = QMessageBox.RejectRole

                def __init__(self, parent=None):
                    self.text = ""
                    self.info = ""
                    self.buttons = {}
                    self._clicked = None
                    shown_dialogs.append(self.__dict__)

                def setIcon(self, icon):
                    pass

                def setWindowTitle(self, title):
                    self.title = title

                def setText(self, text):
                    self.text = text

                def setInformativeText(self, info):
                    self.info = info

                def addButton(self, label, role):
                    token = object()
                    self.buttons[label] = token
                    return token

                def exec(self):
                    # Simulate cashier clicking the "Reprint" button
                    self._clicked = self.buttons.get("Reprint")
                    return 0

                def clickedButton(self):
                    return self._clicked

            stock_before = self._batch_stock()
            with mock.patch("screens.counter_sale.print_counter_sale_bill", side_effect=fake_print), \
                 mock.patch("screens.counter_sale.QMessageBox", FakeMsgBox):
                dialog._on_final_save(print_after_save=True)
                _app.processEvents()

            # Bill committed ONCE, stock deducted ONCE, bill_no preserved
            self.assertEqual(self._count_invoices(), 1)
            self.assertAlmostEqual(self._batch_stock(), stock_before - 2.0, places=2)

            inv_id = print_calls[0][0]
            saved = SalesDAO.get_by_id(inv_id)
            self.assertIsNotNone(saved)
            self.assertTrue((saved["bill_no"] or "").strip())
            self.assertEqual(saved["patient_name"], "OFFLINE PRINTER PATIENT")

            # Dialog message strictly matches requirement with Reprint button
            self.assertEqual(len(shown_dialogs), 1)
            self.assertEqual(shown_dialogs[0]["text"], "Bill saved, print failed — Reprint")
            self.assertIn("Reprint", shown_dialogs[0]["buttons"])

            # Reprint hit the EXACT SAME invoice_id with is_duplicate=True
            self.assertEqual(len(print_calls), 2)
            self.assertEqual(print_calls[0], (inv_id, None))
            self.assertEqual(print_calls[1], (inv_id, True))

            # Still only 1 invoice, stock deducted only once, print_count incremented to 1
            self.assertEqual(self._count_invoices(), 1)
            self.assertAlmostEqual(self._batch_stock(), stock_before - 2.0, places=2)
            self.assertEqual(saved["print_count"], 1)
            self.assertTrue(bool(saved["last_printed_at"]))
        finally:
            page.close()

    def test_03_oserror_on_print_never_rolls_back_saved_bill(self):
        inv_id = self._insert_sale(patient="OSERROR PATIENT", qty=1.0)
        stock_before = self._batch_stock()
        bill_no_before = SalesDAO.get_by_id(inv_id)["bill_no"]
        messages: list[str] = []

        class CloseMsgBox:
            Warning = QMessageBox.Warning
            AcceptRole = QMessageBox.AcceptRole
            RejectRole = QMessageBox.RejectRole

            def __init__(self, parent=None):
                self._close_btn = object()

            def setIcon(self, _): pass
            def setWindowTitle(self, _): pass
            def setText(self, txt): messages.append(txt)
            def setInformativeText(self, _): pass
            def addButton(self, label, role):
                return self._close_btn if label == "Close" else object()
            def exec(self): return 0
            def clickedButton(self): return self._close_btn

        with mock.patch("screens.counter_sale.print_counter_sale_bill", side_effect=OSError("Device offline")), \
             mock.patch("screens.counter_sale.QMessageBox", CloseMsgBox):
            ok = print_saved_bill_safely(inv_id, show_dialog=False)

        self.assertFalse(ok)
        self.assertEqual(messages, ["Bill saved, print failed — Reprint"])
        self.assertEqual(self._count_invoices(), 1)
        self.assertAlmostEqual(self._batch_stock(), stock_before, places=2)
        after = SalesDAO.get_by_id(inv_id)
        self.assertEqual(after["bill_no"], bill_no_before)
        self.assertEqual(after["print_count"], 0)

    def test_04_first_print_original_second_print_auto_duplicate(self):
        inv_id = self._insert_sale(patient="AUTO DUP PATIENT", qty=1.0)
        self.assertFalse(is_bill_reprint(inv_id))

        # First preview/PDF (print_count == 0): NO DUPLICATE stamp
        first_pages = paginate_counter_sale_bill(inv_id)
        self.assertFalse(first_pages[0]["show_duplicate"])
        first_preview = a6.preview_pharmacy_a6_bill(inv_id)
        self.assertNotIn("DUPLICATE", first_preview)

        # First real print succeeds -> print_count == 1
        with mock.patch("database.duplicate_a6_cash_memo.print_a6_cash_memo", return_value=True) as m_print:
            self.assertTrue(print_counter_sale_bill(inv_id, show_dialog=False))
            self.assertFalse(m_print.call_args.kwargs["pages"][0]["show_duplicate"])

        rec1 = SalesDAO.get_by_id(inv_id)
        self.assertEqual(rec1["print_count"], 1)
        self.assertTrue(bool(rec1["last_printed_at"]))
        self.assertTrue(is_bill_reprint(inv_id))

        # Second print automatically has DUPLICATE stamp -> print_count == 2
        second_pages = paginate_counter_sale_bill(inv_id)
        self.assertTrue(second_pages[0]["show_duplicate"])
        second_preview = a6.preview_pharmacy_a6_bill(inv_id)
        self.assertIn("DUPLICATE", second_preview)

        with mock.patch("database.duplicate_a6_cash_memo.print_a6_cash_memo", return_value=True) as m_print:
            self.assertTrue(print_counter_sale_bill(inv_id, show_dialog=False))
            self.assertTrue(m_print.call_args.kwargs["pages"][0]["show_duplicate"])

        rec2 = SalesDAO.get_by_id(inv_id)
        self.assertEqual(rec2["print_count"], 2)

        # Portrait A6 print_pharmacy_a6_bill also records print_count
        with mock.patch("PySide6.QtPrintSupport.QPrinter"), \
             mock.patch("PySide6.QtGui.QPainter") as mock_painter_cls:
            mock_painter = mock_painter_cls.return_value
            mock_painter.begin.return_value = True
            mock_painter.isActive.return_value = False
            mock_painter.viewport.return_value = mock.MagicMock(
                width=lambda: 1000, height=lambda: 1400, x=lambda: 0, y=lambda: 0
            )
            self.assertTrue(a6.print_pharmacy_a6_bill(inv_id, show_dialog=False))
        rec3 = SalesDAO.get_by_id(inv_id)
        self.assertEqual(rec3["print_count"], 3)

        # Direct helper test
        rec4 = record_bill_printed(inv_id)
        self.assertEqual(rec4["print_count"], 4)

    def test_05_duplicate_stamp_regular_gst_and_composition_bill_of_supply(self):
        # 1. Regular GST Sales Bill
        reg_id = self._insert_sale(patient="GST PATIENT", qty=2.0, is_composition=False)
        reg_orig_pdf = Path(self.tmp_dir.name) / "reg_orig.pdf"
        reg_dup_pdf = Path(self.tmp_dir.name) / "reg_dup.pdf"

        a6.generate_pharmacy_a6_bill(reg_id, reg_orig_pdf, is_duplicate=False)
        orig_bytes = reg_orig_pdf.read_bytes()
        self.assertNotIn(b"DUPLICATE", orig_bytes)
        self.assertIn(b"Taxable:", orig_bytes)
        self.assertIn(b"CGST:", orig_bytes)
        self.assertIn(b"SGST:", orig_bytes)
        self.assertIn(b"TEST CARE PHARMACY", orig_bytes)

        a6.generate_pharmacy_a6_bill(reg_id, reg_dup_pdf, is_duplicate=True)
        dup_bytes = reg_dup_pdf.read_bytes()
        self.assertIn(b"DUPLICATE COPY", dup_bytes)
        self.assertIn(b"Taxable:", dup_bytes)
        self.assertIn(b"CGST:", dup_bytes)
        self.assertIn(b"SGST:", dup_bytes)
        self.assertIn(b"TEST CARE PHARMACY", dup_bytes)

        # Landscape A6 Cash Memo renders unclipped DUPLICATE text
        reg_pages = paginate_counter_sale_bill(reg_id, is_duplicate=True)
        self.assertTrue(reg_pages[0]["show_duplicate"])
        p_mock = mock.MagicMock()
        memo_a6.draw_a6_cash_memo_page(p_mock, reg_pages[0])
        drawn = [
            str(c[1][2])
            for c in p_mock.mock_calls
            if len(c) > 1 and len(c[1]) > 2 and isinstance(c[1][2], str)
        ]
        self.assertTrue(any("DUPLICATE" in t for t in drawn), f"Missing DUPLICATE in {drawn}")
        self.assertTrue(any("Taxable:" in t for t in drawn), f"Missing GST breakup in {drawn}")
        self.assertIn("TEST CARE PHARMACY", drawn)

        # PDF export for Landscape A6 also succeeds
        cs_dup_pdf = os.path.join(self.tmp_dir.name, "cs_reg_dup.pdf")
        generate_counter_sale_pdf(reg_id, cs_dup_pdf, is_duplicate=True)
        self.assertTrue(os.path.exists(cs_dup_pdf))
        self.assertGreater(os.path.getsize(cs_dup_pdf), 1000)

        # 2. Composition Bill of Supply
        comp_id = self._insert_sale(patient="COMP PATIENT", qty=2.0, is_composition=True)
        comp_dup_pdf = Path(self.tmp_dir.name) / "comp_dup.pdf"
        a6.generate_pharmacy_a6_bill(comp_id, comp_dup_pdf, is_duplicate=True)
        comp_bytes = comp_dup_pdf.read_bytes()
        self.assertIn(b"Bill of Supply", comp_bytes)
        self.assertIn(b"Composition Taxable Person", comp_bytes)
        self.assertIn(b"DUPLICATE COPY", comp_bytes)
        self.assertIn(b"TEST CARE PHARMACY", comp_bytes)

        # Landscape A6 Bill of Supply + DUPLICATE
        comp_pages = paginate_counter_sale_bill(comp_id, is_duplicate=True)
        p_comp = mock.MagicMock()
        memo_a6.draw_a6_cash_memo_page(p_comp, comp_pages[0])
        comp_drawn = [
            str(c[1][2])
            for c in p_comp.mock_calls
            if len(c) > 1 and len(c[1]) > 2 and isinstance(c[1][2], str)
        ]
        self.assertIn("Bill of Supply", comp_drawn)
        self.assertTrue(any("DUPLICATE" in t for t in comp_drawn), f"Missing DUPLICATE in {comp_drawn}")
        self.assertIn("TEST CARE PHARMACY", comp_drawn)

        # Verify A6 portrait bounds & zero text overlaps with DUPLICATE stamp
        for iid in (reg_id, comp_id):
            pages, _rec = a6.build_sale_pages(iid, is_duplicate=True)
            profile = a6.content_profile(pages, a6.PHARMACY_A6)
            a6.validate_pages(pages, profile)
            for pg in pages:
                self.assertEqual(a6.overlapping_runs(pg), [])

    def test_06_preview_dialog_marks_old_bill_duplicate_and_counter_sale_history_flag(self):
        old_id = self._insert_sale(patient="OLD BILL PATIENT", sale_date="2025-01-15", qty=1.0)
        page = CounterSalePage()
        try:
            # Even with print_count == 0, prior-date bill is marked DUPLICATE from Counter Sale History
            self.assertTrue(page._history_is_duplicate_flag(old_id))

            dlg = CounterSaleBillA6PreviewDialog(old_id, parent=page, is_duplicate=True)
            try:
                self.assertIn("[DUPLICATE]", dlg.windowTitle())
                self.assertEqual(dlg.lbl_stat_copy.text(), "Copy: DUPLICATE")
            finally:
                dlg.close()
        finally:
            page.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
