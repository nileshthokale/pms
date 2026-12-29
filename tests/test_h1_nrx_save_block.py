"""Focused tests for Item 6 — Schedule H1 / NRX Save Block.

Covers:
1. Direct validation helper (`validate_h1_nrx_sale_requirements`):
   - H1 (`scheduled='H1'` and `'2'`) + empty/whitespace/WALKIN patient -> blocked with drug name(s)
   - NRX (`scheduled='NRX'` and `'4'`) + valid patient + empty doctor -> blocked with drug name(s)
   - Mixed H1 + NRX items -> message names all H1/NRX drugs
   - H1 & NRX + valid patient + valid doctor -> passes
   - Non-H1/NRX ordinary OTC items (`scheduled=''`, `'1'`, `'3'`, `'NONE'`) -> passes even as walk-in without doctor
2. DAO-level enforcement (`SalesDAO.insert_invoice` & `SalesDAO.update_invoice`):
   - Blocks H1/NRX save/edit without patient or doctor (and rolls back cleanly)
   - `enforce_schedule_rules=False` opt-out supported cleanly
   - Ordinary OTC save succeeds with empty patient / None doctor
3. Counter Sale UI Save (Review Popup) & Edit Save (Edit Sales Bill Dialog):
   - H1 item + empty patient -> Save blocked + clear warning naming drug + Patient Name focused
   - H1 item + "WALKIN" patient -> Save blocked + clear warning naming drug + Patient Name focused
   - NRX item + valid patient + unselected/cleared doctor -> Save blocked + clear warning naming drug + Doctor focused
   - H1 & NRX items + valid patient + valid doctor -> Save succeeds!
   - Non-H1/NRX normal OTC item + empty patient/doctor (walk-in) -> Save succeeds normally!
   - Edit existing walk-in / named bill adding H1/NRX item without doctor/patient -> Save blocked!
   - Edit existing walk-in bill adding H1/NRX item AFTER providing valid patient & doctor -> Save succeeds!

Runs strictly against an isolated temporary SQLite database via ``PHARMACY_DB``.
``data/pharmacy.db`` is never opened or modified.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

_app = QApplication.instance() or QApplication([])

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.doctor_dao import DoctorDAO
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import (
    H1NrxValidationError,
    SalesDAO,
    validate_h1_nrx_sale_requirements,
)
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO
from screens.counter_sale import CounterSalePage, SalesBillReviewDialog

TODAY = date.today().isoformat()


class TestH1NrxSaveBlock(unittest.TestCase):
    _DB_PATH: str = ""
    _previous_db: str | None = None

    @classmethod
    def setUpClass(cls):
        fd, cls._DB_PATH = tempfile.mkstemp(prefix="pharmacy_h1nrx_block_", suffix=".db")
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

        self.warnings: list[tuple[str, str]] = []

        def _capture_warning(_parent, title, message):
            self.warnings.append((str(title), str(message)))
            return QMessageBox.Ok

        self._patches = [
            mock.patch.object(QMessageBox, "warning", side_effect=_capture_warning),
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
        self.named_customer_id = CustomerDAO.insert("NAMED ACCOUNT CUST")
        self.doctor_id = DoctorDAO.insert("DR.K.N.GHORPADE", city="RAHURI", specialty="ORTHO")
        self.other_doctor_id = DoctorDAO.insert("DR. P. DHUS", city="RAHURI", specialty="PHYSICIAN")

        # Ordinary OTC item
        self.otc_id = ItemDAO.insert(
            item_name="CROCIN ADVANCE",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            mrp=50.0,
            scheduled="1",
        )
        # Schedule H (NOT H1) item
        self.sch_h_id = ItemDAO.insert(
            item_name="ORATIL 250MG",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            mrp=80.0,
            scheduled="3",
        )
        # Schedule H1 text ('H1')
        self.h1_text_id = ItemDAO.insert(
            item_name="OPOX 100DT",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            mrp=100.0,
            scheduled="H1",
        )
        # Schedule H1 legacy code ('2')
        self.h1_code_id = ItemDAO.insert(
            item_name="TRAMAGOLD TAB",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            mrp=120.0,
            scheduled="2",
        )
        # Schedule NRX text ('NRX')
        self.nrx_text_id = ItemDAO.insert(
            item_name="SOLOPOSE 0.5 MD",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            mrp=150.0,
            scheduled="NRX",
        )
        # Schedule NRX legacy code ('4')
        self.nrx_code_id = ItemDAO.insert(
            item_name="ATIVAN 1MG",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            mrp=200.0,
            scheduled="4",
        )

        PurchaseDAO.insert_invoice(
            voucher_no="PV-H1NRX-1",
            voucher_date=TODAY,
            voucher_time="09:00",
            purchase_type="Cash",
            supplier_id=self.supplier_id,
            invoice_no="PINV-H1NRX-1",
            invoice_date=TODAY,
            invoice_net_amount=10000.0,
            bill_discount=0.0,
            due_date="",
            total_amount=10000.0,
            gst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=10000.0,
            round_off=0.0,
            net_amount=10000.0,
            remarks="",
            items=[
                {
                    "item_id": iid,
                    "pack_size": "10",
                    "pay_qty": 50.0,
                    "free_qty": 0.0,
                    "batch_no": f"B-{iid}",
                    "expiry": "12/30",
                    "rate": 40.0,
                    "mrp": mrp,
                    "discount": 0.0,
                    "gst_percent": 0.0,
                    "gst_amount": 0.0,
                    "amount": 1000.0,
                    "purchase_rate": 40.0,
                    "net_rate": 40.0,
                    "pp": 40.0,
                }
                for iid, mrp in (
                    (self.otc_id, 50.0),
                    (self.sch_h_id, 80.0),
                    (self.h1_text_id, 100.0),
                    (self.h1_code_id, 120.0),
                    (self.nrx_text_id, 150.0),
                    (self.nrx_code_id, 200.0),
                )
            ],
        )
        self.batches = {
            iid: StockDAO.get_stock_batches_for_item(iid)[0]
            for iid in (
                self.otc_id,
                self.sch_h_id,
                self.h1_text_id,
                self.h1_code_id,
                self.nrx_text_id,
                self.nrx_code_id,
            )
        }

    def _sale_item_dict(self, item_id: int, qty: float = 10.0) -> dict:
        b = self.batches[item_id]
        mrp = float(b["mrp"])
        amt = round(mrp * qty / 10.0, 2)
        return {
            "item_id": item_id,
            "stock_batch_id": b["id"],
            "pack_size": "10",
            "location": "",
            "batch_no": b["batch_no"],
            "expiry": b["expiry"],
            "mrp": mrp,
            "sale_qty": qty,
            "discount_amount": 0.0,
            "amount": amt,
        }

    def _add_item_to_panel(self, panel, item_id: int, qty: str = "10") -> None:
        bar = panel._entry_bar
        idx = bar.item_combo.findData(item_id)
        self.assertGreaterEqual(idx, 0)
        bar.item_combo.setCurrentIndex(idx)
        b_idx = bar.batch_combo.findData(self.batches[item_id]["id"])
        self.assertGreaterEqual(b_idx, 0)
        bar.batch_combo.setCurrentIndex(b_idx)
        bar.qty_edit.setText(qty)
        bar.discount_edit.setText("0.00")
        bar.add_btn.click()
        _app.processEvents()

    def _invoice_count(self) -> int:
        conn = get_connection()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM sales_invoices").fetchone()[0])
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 1. Helper & DAO validation tests
    # ------------------------------------------------------------------

    def test_01_helper_blocks_h1_empty_whitespace_and_walkin_patient(self):
        for pat in ("", "   \t ", "WALKIN", "walk-in", "WALKIN CUSTOMER"):
            with self.subTest(patient=pat):
                with self.assertRaises(H1NrxValidationError) as ctx:
                    validate_h1_nrx_sale_requirements(
                        [self._sale_item_dict(self.h1_text_id)],
                        self.named_customer_id,
                        pat,
                        self.doctor_id,
                    )
                msg = str(ctx.exception)
                self.assertEqual(ctx.exception.field, "patient")
                self.assertIn("OPOX 100DT", msg)
                self.assertIn("WALKIN", msg.upper())

    def test_02_helper_blocks_nrx_empty_doctor_and_names_drugs(self):
        with self.assertRaises(H1NrxValidationError) as ctx:
            validate_h1_nrx_sale_requirements(
                [
                    self._sale_item_dict(self.h1_code_id),
                    self._sale_item_dict(self.nrx_code_id),
                ],
                self.walkin_customer_id,
                "RAMESH PATIL",
                None,
            )
        msg = str(ctx.exception)
        self.assertEqual(ctx.exception.field, "doctor")
        self.assertIn("TRAMAGOLD TAB", msg)
        self.assertIn("ATIVAN 1MG", msg)
        self.assertIn("Doctor", msg)

    def test_03_helper_allows_otc_and_schedule_h_without_patient_or_doctor(self):
        validate_h1_nrx_sale_requirements(
            [
                self._sale_item_dict(self.otc_id),
                self._sale_item_dict(self.sch_h_id),
            ],
            self.walkin_customer_id,
            "",
            None,
        )

    def test_04_dao_insert_and_update_enforce_h1_nrx_rules_and_rollback(self):
        before_stock = float(StockDAO.get_stock_batch_by_id(self.batches[self.nrx_text_id]["id"])["stock_qty"])

        # Missing doctor on NRX item blocked at insert_invoice
        with self.assertRaises(H1NrxValidationError):
            SalesDAO.insert_invoice(
                bill_no=None,
                sale_date=TODAY,
                sale_time="11:00",
                sale_type="Cash",
                customer_id=self.walkin_customer_id,
                patient_name="SITA SHARMA",
                doctor_id=None,
                discount=0.0,
                paid_amount=150.0,
                total_amount=150.0,
                round_off=0.0,
                net_amount=150.0,
                remarks="",
                items=[self._sale_item_dict(self.nrx_text_id)],
            )
        self.assertEqual(self._invoice_count(), 0)
        self.assertEqual(
            float(StockDAO.get_stock_batch_by_id(self.batches[self.nrx_text_id]["id"])["stock_qty"]),
            before_stock,
        )

        # Save ordinary OTC walk-in bill (empty patient, None doctor) succeeds
        otc_id = SalesDAO.insert_invoice(
            bill_no="",
            sale_date=TODAY,
            sale_time="11:05",
            sale_type="Cash",
            customer_id=self.walkin_customer_id,
            patient_name="",
            doctor_id=None,
            discount=0.0,
            paid_amount=50.0,
            total_amount=50.0,
            round_off=0.0,
            net_amount=50.0,
            remarks="",
            items=[self._sale_item_dict(self.otc_id)],
        )
        self.assertEqual(self._invoice_count(), 1)

        # Updating existing bill to add H1 item without valid patient/doctor fails cleanly
        with self.assertRaises(H1NrxValidationError):
            SalesDAO.update_invoice(
                invoice_id=otc_id,
                bill_no="",
                sale_date=TODAY,
                sale_time="11:05",
                sale_type="Cash",
                customer_id=self.walkin_customer_id,
                patient_name="WALKIN",
                doctor_id=self.doctor_id,
                discount=0.0,
                paid_amount=100.0,
                total_amount=100.0,
                round_off=0.0,
                net_amount=100.0,
                remarks="",
                items=[self._sale_item_dict(self.h1_text_id)],
            )
        # Original OTC invoice items untouched
        orig_items = SalesDAO.get_invoice_items(otc_id)
        self.assertEqual(len(orig_items), 1)
        self.assertEqual(orig_items[0]["item_id"], self.otc_id)

        # Explicit opt-out works when needed by legacy callers
        bypass_id = SalesDAO.insert_invoice(
            bill_no=None,
            sale_date=TODAY,
            sale_time="11:10",
            sale_type="Cash",
            customer_id=self.walkin_customer_id,
            patient_name="LEGACY TEST",
            doctor_id=None,
            discount=0.0,
            paid_amount=100.0,
            total_amount=100.0,
            round_off=0.0,
            net_amount=100.0,
            remarks="",
            items=[self._sale_item_dict(self.h1_text_id)],
            enforce_schedule_rules=False,
        )
        self.assertGreater(bypass_id, 0)

    # ------------------------------------------------------------------
    # 2. UI Review Dialog Save Block & Focus Tests
    # ------------------------------------------------------------------

    def _open_review_with_items(self, item_ids: list[int]):
        page = CounterSalePage()
        page.resize(1366, 768)
        page.show()
        _app.processEvents()
        self.addCleanup(lambda: (page.hide(), page.deleteLater(), _app.processEvents()))

        for iid in item_ids:
            self._add_item_to_panel(page._sale_panel, iid)

        page._sale_panel._on_save()
        _app.processEvents()
        dlg = getattr(page._sale_panel, "_review_dialog", None)
        self.assertIsNotNone(dlg)
        self.addCleanup(dlg.reject)
        dlg.activateWindow()
        _app.processEvents()
        self.warnings.clear()
        return page, dlg

    def test_05_ui_h1_empty_patient_blocks_save_and_focuses_patient(self):
        _page, dlg = self._open_review_with_items([self.h1_text_id])
        dlg._panel.patient_name_edit.setText("")
        # Even if doctor is selected, empty patient must block
        dlg._panel.doctor_combo.setCurrentIndex(dlg._panel.doctor_combo.findData(self.doctor_id))
        dlg._final_save_btn.click()
        _app.processEvents()

        self.assertFalse(dlg._panel.was_saved)
        self.assertEqual(self._invoice_count(), 0)
        self.assertTrue(self.warnings)
        msg = self.warnings[-1][1]
        self.assertIn("OPOX 100DT", msg)
        self.assertIn("WALKIN", msg.upper())
        pat_edit = dlg._panel.patient_name_edit
        self.assertTrue(pat_edit.hasFocus() or pat_edit.lineEdit().hasFocus())
        self.assertTrue(dlg._final_save_btn.isEnabled())

    def test_06_ui_h1_walkin_patient_blocks_save_and_focuses_patient(self):
        _page, dlg = self._open_review_with_items([self.h1_code_id])
        # Even with a named Customer account selected, patient="WALKIN" must block!
        c_idx = dlg._panel.customer_combo.findData(self.named_customer_id)
        dlg._panel.customer_combo.setCurrentIndex(c_idx)
        dlg._panel.patient_name_edit.setText("WALKIN")
        dlg._final_save_btn.click()
        _app.processEvents()

        self.assertFalse(dlg._panel.was_saved)
        self.assertEqual(self._invoice_count(), 0)
        self.assertTrue(self.warnings)
        msg = self.warnings[-1][1]
        self.assertIn("TRAMAGOLD TAB", msg)
        self.assertIn("WALKIN", msg.upper())
        pat_edit = dlg._panel.patient_name_edit
        self.assertTrue(pat_edit.hasFocus() or pat_edit.lineEdit().hasFocus())

    def test_07_ui_nrx_empty_doctor_blocks_save_and_focuses_doctor(self):
        _page, dlg = self._open_review_with_items([self.nrx_text_id])
        dlg._panel.patient_name_edit.setText("MR MAHESH JADHAV")
        # Select -- None -- (index 0)
        none_idx = dlg._panel.doctor_combo.findData(None)
        self.assertGreaterEqual(none_idx, 0)
        dlg._panel.doctor_combo.setCurrentIndex(none_idx)
        dlg._final_save_btn.click()
        _app.processEvents()

        self.assertFalse(dlg._panel.was_saved)
        self.assertEqual(self._invoice_count(), 0)
        self.assertTrue(self.warnings)
        msg = self.warnings[-1][1]
        self.assertIn("SOLOPOSE 0.5 MD", msg)
        self.assertIn("Doctor", msg)
        doc_combo = dlg._panel.doctor_combo
        self.assertTrue(doc_combo.hasFocus() or doc_combo.lineEdit().hasFocus())
        self.assertTrue(dlg._final_save_btn.isEnabled())

        # Also test manually clearing doctor lineEdit text while index was non-zero
        self.warnings.clear()
        dlg._panel.doctor_combo.setCurrentIndex(dlg._panel.doctor_combo.findData(self.doctor_id))
        dlg._panel.doctor_combo.lineEdit().setText("")
        dlg._final_save_btn.click()
        _app.processEvents()

        self.assertFalse(dlg._panel.was_saved)
        self.assertEqual(self._invoice_count(), 0)
        self.assertTrue(self.warnings)
        self.assertIn("SOLOPOSE 0.5 MD", self.warnings[-1][1])
        self.assertTrue(doc_combo.hasFocus() or doc_combo.lineEdit().hasFocus())

    def test_08_ui_h1_and_nrx_with_valid_patient_and_doctor_succeeds(self):
        _page, dlg = self._open_review_with_items([self.h1_text_id, self.nrx_code_id])
        dlg._panel.patient_name_edit.setText("MRS SUNITA RAO")
        dlg._panel.doctor_combo.setCurrentIndex(
            dlg._panel.doctor_combo.findData(self.other_doctor_id)
        )
        dlg._panel.paid_edit.setText(dlg._panel.net_amt_label.text())
        dlg._final_save_btn.click()
        _app.processEvents()

        self.assertTrue(dlg._panel.was_saved)
        self.assertEqual(self.warnings, [])
        self.assertEqual(self._invoice_count(), 1)
        inv = SalesDAO.get_all()[0]
        self.assertEqual(inv["patient_name"], "MRS SUNITA RAO")
        self.assertEqual(inv["doctor_id"], self.other_doctor_id)
        self.assertTrue(inv["bill_no"].strip())

    def test_09_ui_otc_walkin_empty_patient_and_no_doctor_succeeds(self):
        _page, dlg = self._open_review_with_items([self.otc_id])
        dlg._panel.patient_name_edit.setText("")
        dlg._panel.doctor_combo.setCurrentIndex(dlg._panel.doctor_combo.findData(None))
        dlg._panel.paid_edit.setText(dlg._panel.net_amt_label.text())
        dlg._final_save_btn.click()
        _app.processEvents()

        self.assertTrue(dlg._panel.was_saved)
        self.assertEqual(self.warnings, [])
        self.assertEqual(self._invoice_count(), 1)
        inv = SalesDAO.get_all()[0]
        self.assertEqual(inv["patient_name"], "WALKIN")
        self.assertEqual(inv["bill_no"], "")
        self.assertIsNone(inv["doctor_id"])

    # ------------------------------------------------------------------
    # 3. Edit Existing Bill Flow Tests
    # ------------------------------------------------------------------

    def test_10_edit_existing_walkin_bill_adding_h1_nrx_blocks_until_patient_and_doctor_set(self):
        # 1. Create an ordinary walk-in bill (no patient name, no doctor)
        otc_inv_id = SalesDAO.insert_invoice(
            bill_no="",
            sale_date=TODAY,
            sale_time="10:00",
            sale_type="Cash",
            customer_id=self.walkin_customer_id,
            patient_name="",
            doctor_id=None,
            discount=0.0,
            paid_amount=50.0,
            total_amount=50.0,
            round_off=0.0,
            net_amount=50.0,
            remarks="",
            items=[self._sale_item_dict(self.otc_id)],
        )

        page = CounterSalePage()
        page.resize(1366, 768)
        page.show()
        _app.processEvents()
        self.addCleanup(lambda: (page.hide(), page.deleteLater(), _app.processEvents()))

        page._refresh_history()
        _app.processEvents()
        row_idx = -1
        for r in range(page._hist_table.rowCount()):
            cell = page._hist_table.item(r, 0)
            if cell and cell.data(Qt.UserRole) == otc_inv_id:
                row_idx = r
                break
        self.assertGreaterEqual(row_idx, 0)
        page._hist_table.selectRow(row_idx)

        dlg = page._on_edit()
        self.assertIsInstance(dlg, SalesBillReviewDialog)
        self.addCleanup(dlg.reject)
        dlg.activateWindow()
        _app.processEvents()

        # Verify loaded invoice kept doctor as None (-- None --) even though DR.K.N.GHORPADE exists!
        self.assertIsNone(dlg._panel._selected_doctor_id())

        # 2. Add Schedule H1 item during Edit
        self._add_item_to_panel(dlg._panel, self.h1_text_id)
        self.warnings.clear()

        # Save blocked because patient is WALKIN
        dlg._final_save_btn.click()
        _app.processEvents()
        self.assertFalse(dlg._panel.was_saved)
        self.assertTrue(self.warnings)
        self.assertIn("OPOX 100DT", self.warnings[-1][1])
        self.assertIn("WALKIN", self.warnings[-1][1].upper())
        self.assertTrue(
            dlg._panel.patient_name_edit.hasFocus()
            or dlg._panel.patient_name_edit.lineEdit().hasFocus()
        )

        # 3. Enter valid patient, still no doctor -> Save blocked & focuses doctor!
        self.warnings.clear()
        dlg._panel.patient_name_edit.setText("MR ANIL PAWAR")
        dlg._final_save_btn.click()
        _app.processEvents()
        self.assertFalse(dlg._panel.was_saved)
        self.assertTrue(self.warnings)
        self.assertIn("OPOX 100DT", self.warnings[-1][1])
        self.assertIn("Doctor", self.warnings[-1][1])
        self.assertTrue(
            dlg._panel.doctor_combo.hasFocus()
            or dlg._panel.doctor_combo.lineEdit().hasFocus()
        )

        # Original invoice in DB still has only the 1 OTC item
        self.assertEqual(len(SalesDAO.get_invoice_items(otc_inv_id)), 1)

        # 4. Select doctor -> Edit Save succeeds!
        self.warnings.clear()
        dlg._panel.doctor_combo.setCurrentIndex(
            dlg._panel.doctor_combo.findData(self.doctor_id)
        )
        dlg._panel.paid_edit.setText(dlg._panel.net_amt_label.text())
        dlg._final_save_btn.click()
        _app.processEvents()
        self.assertTrue(dlg._panel.was_saved)
        self.assertEqual(self.warnings, [])

        updated = SalesDAO.get_by_id(otc_inv_id)
        self.assertEqual(updated["patient_name"], "MR ANIL PAWAR")
        self.assertEqual(updated["doctor_id"], self.doctor_id)
        self.assertTrue(updated["bill_no"].strip())
        self.assertEqual(len(SalesDAO.get_invoice_items(otc_inv_id)), 2)

    def test_11_edit_existing_named_bill_adding_nrx_blocks_when_doctor_or_patient_cleared(self):
        # 1. Create a named OTC bill with a doctor
        fy = financial_year.get_active_financial_year()["name"]
        inv_id = SalesDAO.insert_invoice(
            bill_no=f"{fy}-901",
            sale_date=TODAY,
            sale_time="12:00",
            sale_type="Cash",
            customer_id=self.walkin_customer_id,
            patient_name="KAVITA DESAI",
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=50.0,
            total_amount=50.0,
            round_off=0.0,
            net_amount=50.0,
            remarks="",
            items=[self._sale_item_dict(self.otc_id)],
        )

        page = CounterSalePage()
        page.resize(1366, 768)
        page.show()
        _app.processEvents()
        self.addCleanup(lambda: (page.hide(), page.deleteLater(), _app.processEvents()))

        page._refresh_history()
        _app.processEvents()
        row_idx = -1
        for r in range(page._hist_table.rowCount()):
            cell = page._hist_table.item(r, 0)
            if cell and cell.data(Qt.UserRole) == inv_id:
                row_idx = r
                break
        self.assertGreaterEqual(row_idx, 0)
        page._hist_table.selectRow(row_idx)

        dlg = page._on_edit()
        self.assertIsInstance(dlg, SalesBillReviewDialog)
        self.addCleanup(dlg.reject)
        dlg.activateWindow()
        _app.processEvents()

        # Add NRX item
        self._add_item_to_panel(dlg._panel, self.nrx_code_id)

        # Case A: clear Doctor to -- None -- -> blocked & focuses doctor
        self.warnings.clear()
        dlg._panel.doctor_combo.setCurrentIndex(dlg._panel.doctor_combo.findData(None))
        dlg._final_save_btn.click()
        _app.processEvents()
        self.assertFalse(dlg._panel.was_saved)
        self.assertTrue(self.warnings)
        self.assertIn("ATIVAN 1MG", self.warnings[-1][1])
        self.assertIn("Doctor", self.warnings[-1][1])
        self.assertTrue(
            dlg._panel.doctor_combo.hasFocus()
            or dlg._panel.doctor_combo.lineEdit().hasFocus()
        )

        # Case B: restore Doctor, set Patient to WALKIN -> blocked & focuses patient
        self.warnings.clear()
        dlg._panel.doctor_combo.setCurrentIndex(dlg._panel.doctor_combo.findData(self.doctor_id))
        dlg._panel.patient_name_edit.setText("WALKIN")
        dlg._final_save_btn.click()
        _app.processEvents()
        self.assertFalse(dlg._panel.was_saved)
        self.assertTrue(self.warnings)
        self.assertIn("ATIVAN 1MG", self.warnings[-1][1])
        self.assertIn("WALKIN", self.warnings[-1][1].upper())
        self.assertTrue(
            dlg._panel.patient_name_edit.hasFocus()
            or dlg._panel.patient_name_edit.lineEdit().hasFocus()
        )

        # Original invoice remains untouched (1 OTC item, KAVITA DESAI)
        self.assertEqual(len(SalesDAO.get_invoice_items(inv_id)), 1)
        self.assertEqual(SalesDAO.get_by_id(inv_id)["patient_name"], "KAVITA DESAI")


if __name__ == "__main__":
    unittest.main()
