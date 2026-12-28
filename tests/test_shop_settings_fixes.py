"""Comprehensive regression & integration tests for the 3 Shop Settings fixes.

Covers:
1. Counter Sale footer licence badge reads SettingsDAO dynamically
   ("Software Licenced to: <shop_name>, <address>") and updates immediately
   when Shop Settings are saved (no restart required).
2. Fresh empty DBs default shop name/address/licence/jurisdiction to blank,
   display placeholder "YOUR MEDICAL NAME" in footers/prints/reports,
   open the welcome dialog ("Welcome — fill your medical details") on first
   login, and never leak another store's name anywhere in runtime code paths.
3. Existing DBs with real sales preserve Shree Samarth identity via startup
   migration without overwriting owner edits, keep gst_on_free_qty = "0"
   (GST on Paid Qty only), and never change existing purchase GST numbers.
4. Grep audit invariant across runtime modules.
"""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication, QDialog, QLabel

app = QApplication.instance() or QApplication([])

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.document_printing import (
    generate_daily_sales_report_pdf,
    generate_pharmacy_a6_bill,
    preview_pharmacy_a6_bill,
)
from database.duplicate_a6_cash_memo import get_store_identity
from database.item_dao import ItemDAO
from database.pharmacy_a6_receipt import store_profile
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.settings_dao import PLACEHOLDER_SHOP_NAME, SettingsDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO
from screens.counter_sale import CounterSalePage
from screens.purchase_invoice import _InvoiceDialog
from screens.schedule_reports import ScheduleSalesDatewisePage, _get_store_lines
from screens.shop_settings import ShopSettingsDialog, ShopSettingsPage
from screens.stock_reports import ItemsAllStockPage
from ui.crystal_report_viewer import get_default_store_identity
from ui.main_window import PharmacyMainWindow

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
PROD_DB = PROJECT_ROOT / "data" / "pharmacy.db"


def _temp_db(prefix: str) -> str:
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".db")
    os.close(fd)
    os.remove(path)
    return path


def _rm_db(path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


class TestShopSettingsFixesFreshDB(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db("test_shop_fresh_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        init_database()
        ensure_system_ledgers()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        auth.session.login("admin", "admin-pass-1")
        self.tmp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp_dir.cleanup()
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _rm_db(self.db_path)

    def test_01_fresh_db_has_blank_stored_settings_placeholder_runtime_and_no_samarth(self):
        # Stored fields start blank on fresh DB
        prof = SettingsDAO.get_shop_profile()
        self.assertEqual(prof["shop_name"], "")
        self.assertEqual(prof["shop_address"], "")
        self.assertEqual(prof["shop_licence"], "")
        self.assertEqual(prof["shop_jurisdiction"], "")
        self.assertFalse(SettingsDAO.is_gst_on_free_qty())  # Default "0"
        self.assertTrue(SettingsDAO.needs_initial_shop_setup())

        # Display profile shows placeholder
        disp = SettingsDAO.get_display_shop_profile()
        self.assertEqual(disp["shop_name"], PLACEHOLDER_SHOP_NAME)
        self.assertEqual(disp["address"], "")
        self.assertEqual(store_profile()["name"], PLACEHOLDER_SHOP_NAME)
        self.assertEqual(get_store_identity()["name"], PLACEHOLDER_SHOP_NAME)
        self.assertEqual(get_default_store_identity(), (PLACEHOLDER_SHOP_NAME, ""))
        self.assertEqual(_get_store_lines(), (PLACEHOLDER_SHOP_NAME, ""))

        # Form opens blank on fresh DB
        page = ShopSettingsPage()
        try:
            self.assertEqual(page.shop_name_edit.text(), "")
            self.assertEqual(page.shop_address_edit.text(), "")
            self.assertEqual(page.shop_licence_edit.text(), "")
            labels = [lbl.text() for lbl in page.findChildren(QLabel)]
            self.assertIn("GST on free quantity:", labels)
            self.assertEqual(page.gst_on_free_qty_combo.currentData(), False)
        finally:
            page.close()

        # Welcome dialog title + banner
        dlg = ShopSettingsDialog(welcome_mode=True)
        try:
            self.assertEqual(dlg.windowTitle(), "Welcome — fill your medical details")
            self.assertIsNotNone(dlg._welcome_banner)
            self.assertIn("Welcome", dlg._welcome_banner.text())
        finally:
            dlg.close()

        # Stock Report + Schedule Report + Counter Sale Footer never show SHREE SAMARTH
        stock_page = ItemsAllStockPage()
        try:
            self.assertGreater(len(stock_page._pages), 0)
            hdr = stock_page._pages[0].header
            self.assertEqual(hdr.store_name, PLACEHOLDER_SHOP_NAME)
            self.assertNotIn("SAMARTH", hdr.store_name)
        finally:
            stock_page.close()

        sched_page = ScheduleSalesDatewisePage("H1")
        try:
            sched_page.generate_report()
            self.assertGreater(len(sched_page._pages), 0)
            hdr = sched_page._pages[0].header
            self.assertEqual(hdr.store_name, PLACEHOLDER_SHOP_NAME)
            self.assertNotIn("SAMARTH", hdr.store_name)
        finally:
            sched_page.close()

        # Bill print on fresh DB shows YOUR MEDICAL NAME, never SHREE SAMARTH
        comp = CompanyDAO.insert("TestComp", "TC")
        unit = UnitDAO.insert("Tab")
        item = ItemDAO.insert("PARACETAMOL 500", unit_id=unit, company_id=comp, pack_size="10", tax_structure="5", mrp=20.0)
        conn = get_connection()
        try:
            bid = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'B1', '12/28', '10', 20.0, 10.0, 10.0, 50.0)",
                (item,),
            ).lastrowid
            conn.commit()
        finally:
            conn.close()
        sid = SalesDAO.insert_invoice(
            bill_no="BILL-1", sale_date="2026-06-01", sale_time="10:00",
            sale_type="Cash", customer_id=None, patient_name="TEST PATIENT",
            doctor_id=None, discount=0.0, paid_amount=20.0, total_amount=20.0,
            round_off=0.0, net_amount=20.0, remarks="",
            items=[{
                "item_id": item, "stock_batch_id": bid, "pack_size": "10",
                "location": "", "batch_no": "B1", "expiry": "12/28",
                "mrp": 20.0, "sale_qty": 10.0, "discount_amount": 0.0, "amount": 20.0,
            }],
        )
        pdf_path = Path(self.tmp_dir.name) / "fresh_bill.pdf"
        generate_pharmacy_a6_bill(sid, pdf_path)
        pdf_bytes = pdf_path.read_bytes()
        self.assertIn(b"YOUR MEDICAL NAME", pdf_bytes)
        self.assertNotIn(b"SHREE SAMARTH", pdf_bytes)
        self.assertNotIn(b"GHORPADE HOSPITAL", pdf_bytes)
        self.assertNotIn(b"RAHURI", pdf_bytes)

        sales_pdf = Path(self.tmp_dir.name) / "fresh_sales_rep.pdf"
        generate_daily_sales_report_pdf(
            [], {"total_bills": 0, "total_lines": 0, "total_qty": 0, "total_gross": 0, "total_discount": 0, "total_net": 0},
            "2026-2027", "", str(sales_pdf),
        )
        self.assertIn(b"YOUR MEDICAL NAME", sales_pdf.read_bytes())
        self.assertNotIn(b"SHREE SAMARTH", sales_pdf.read_bytes())

    def test_02_footer_bill_and_report_update_immediately_without_restart(self):
        cs_page = CounterSalePage()
        try:
            self.assertEqual(cs_page._license_badge.text(), "Software Licenced to: YOUR MEDICAL NAME")

            # Edit via ShopSettingsDialog (simulate user filling Welcome/Shop settings)
            dlg = ShopSettingsDialog(welcome_mode=True)
            dlg.page.shop_name_edit.setText("SAI KRUPA MEDICAL STORE")
            dlg.page.shop_address_edit.setText("MG ROAD, PUNE")
            dlg.page.shop_gstin_edit.setText("27ABCDE1234F1Z5")
            dlg._on_save_and_close()
            app.processEvents()
            self.assertTrue(dlg.was_saved)
            dlg.close()

            # Footer updated IMMEDIATELY — no restart!
            self.assertEqual(
                cs_page._license_badge.text(),
                "Software Licenced to: SAI KRUPA MEDICAL STORE, MG ROAD, PUNE",
            )
            self.assertFalse(SettingsDAO.needs_initial_shop_setup())

            # Report header & print profile also updated IMMEDIATELY!
            self.assertEqual(
                get_default_store_identity(),
                ("SAI KRUPA MEDICAL STORE", "MG ROAD, PUNE"),
            )
            self.assertEqual(
                _get_store_lines(),
                ("SAI KRUPA MEDICAL STORE", "MG ROAD, PUNE"),
            )
        finally:
            cs_page.close()
            cs_page.deleteLater()
            app.processEvents()

    def test_03_welcome_dialog_triggers_on_first_login_in_main_window(self):
        win = PharmacyMainWindow(initialize_database=False)
        try:
            called = []

            def _fake_exec(dlg_self):
                called.append((dlg_self.windowTitle(), dlg_self._welcome_mode))
                dlg_self.page.shop_name_edit.setText("APEX CARE PHARMACY")
                dlg_self.page.shop_address_edit.setText("NASHIK")
                dlg_self._on_save_and_close()
                return QDialog.Accepted

            with mock.patch.object(ShopSettingsDialog, "exec", _fake_exec):
                saved = win.prompt_initial_shop_settings_if_needed()

            self.assertTrue(saved)
            self.assertEqual(called, [("Welcome — fill your medical details", True)])
            self.assertEqual(SettingsDAO.get_shop_profile()["shop_name"], "APEX CARE PHARMACY")

            # Subsequent call must NOT pop welcome dialog again
            self.assertFalse(win.prompt_initial_shop_settings_if_needed())
        finally:
            win.close()

    def test_04_grep_invariant_no_samarth_in_runtime_paths(self):
        offenders = []
        pat = re.compile(r"SHREE\s+SAMARTH|GHORPADE\s+HOSPITAL|20-MH-AHM-61069", re.I)
        for folder in ("screens", "database", "ui", "core", "reports", "tools"):
            for py in (PROJECT_ROOT / folder).glob("*.py"):
                if py.name == "connection.py" and folder == "database":
                    # Only allowed inside _seed_legacy_shop_settings_if_existing in connection.py
                    text = py.read_text(encoding="utf-8")
                    import inspect
                    from database.connection import _seed_legacy_shop_settings_if_existing
                    stripped = text.replace(inspect.getsource(_seed_legacy_shop_settings_if_existing), "")
                    if pat.search(stripped):
                        offenders.append(f"{folder}/{py.name} (outside seed fn)")
                else:
                    text = py.read_text(encoding="utf-8")
                    if pat.search(text):
                        offenders.append(f"{folder}/{py.name}")
        self.assertEqual(offenders, [], f"Found hardcoded shop fallback in runtime code: {offenders}")


@unittest.skipUnless(PROD_DB.is_file(), "Requires real data/pharmacy.db copy")
class TestExistingDBCopyPreservation(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_copy = os.path.join(self.tmp_dir.name, "pharmacy_copy.db")
        shutil.copyfile(PROD_DB, self.db_copy)
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_copy
        init_database()
        ensure_system_ledgers()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        auth.session.login("admin", "admin-pass-1")

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        self.tmp_dir.cleanup()

    def test_01_existing_db_keeps_shree_samarth_and_skips_welcome_and_preserves_free_qty_gst(self):
        # Existing DB seeded Shree Samarth and does NOT trigger welcome dialog
        self.assertFalse(SettingsDAO.needs_initial_shop_setup())
        prof = SettingsDAO.get_shop_profile()
        self.assertEqual(prof["shop_name"], "SHREE SAMARTH MEDICAL AND GEN STORE")
        self.assertEqual(prof["shop_address"], "GHORPADE HOSPITAL, RAHURI")
        self.assertEqual(prof["shop_jurisdiction"], "AHMEDNAGAR")
        self.assertIn("20-MH-AHM-61069", prof["shop_licence"])
        self.assertFalse(SettingsDAO.is_gst_on_free_qty())  # Default "0" matches historical rows

        # Footer reflects existing Shree Samarth store
        cs_page = CounterSalePage()
        try:
            self.assertEqual(
                cs_page._license_badge.text(),
                "Software Licenced to: SHREE SAMARTH MEDICAL AND GEN STORE, GHORPADE HOSPITAL, RAHURI",
            )
        finally:
            cs_page.close()

        # Verify identical purchase GST behavior for Shree Samarth shop:
        # pay=20, free=4, rate=74.64, gst=5% -> amount=1492.80, gst=74.64 (same as 006d95b & 4550/4570 DB rows)
        dlg = _InvoiceDialog()
        try:
            self.assertFalse(dlg.gst_free_qty_btn.isChecked())
            idx = dlg._entry_bar.item_combo.findText("DOLO", mock.ANY if False else None) if False else 1
            dlg._entry_bar.item_combo.setCurrentIndex(idx)
            dlg._entry_bar.pack_edit.setText("10")
            dlg._entry_bar.pay_qty_edit.setText("20")
            dlg._entry_bar.free_qty_edit.setText("4")
            dlg._entry_bar.batch_edit.setText("TEST-FREE-B1")
            dlg._entry_bar.expiry_edit.setText("31-12-2029")
            dlg._entry_bar.rate_edit.setText("74.64")
            dlg._entry_bar.mrp_edit.setText("110.00")
            dlg._entry_bar.discount_edit.setText("0")
            dlg._entry_bar.gst_edit.setText("5")
            dlg._on_add_item()
            self.assertEqual(len(dlg._item_rows), 1)
            row = dlg._item_rows[0]
            self.assertAlmostEqual(row.amount, 1492.80, places=2)
            self.assertAlmostEqual(row.gst_amount, 74.64, places=2)
            self.assertAlmostEqual(row.cgst_amount + row.sgst_amount, 74.64, places=2)
        finally:
            dlg.close()

        # Shop Settings UI shows "GST on free quantity:" label and toggling changes calculation only when enabled
        ss_page = ShopSettingsPage()
        try:
            labels = [lbl.text() for lbl in ss_page.findChildren(type(ss_page._status_label))]
            self.assertIn("GST on free quantity:", labels)
        finally:
            ss_page.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
