"""Focused tests for ITEM 7 — HSN Code (Schema, Item Master, Bulk Edit, Purchase/Sale lines, GST Report HSN Summary)."""

from __future__ import annotations

import csv
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import openpyxl
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

app = QApplication.instance() or QApplication([])

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import CreditNoteDAO
from database.customer_dao import CustomerDAO
from database.debit_note_dao import DebitNoteDAO
from database.gst_report_dao import GSTReportDAO
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.settings_dao import SettingsDAO
from database.supplier_dao import SupplierDAO
from database.tax_structures import normalize_hsn_code, validate_hsn_code
from database.unit_dao import UnitDAO
from screens.counter_sale import CounterSalePage, SalesBillReviewDialog
from screens.gst_report import GSTReportPage
from screens.item_master import ItemMasterPage, _ItemDialog
from screens.purchase_invoice import _InvoiceDialog
from ui import theme


PROD_DB = os.path.abspath(
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "pharmacy.db")
)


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


class TestHSNCodeEndToEnd(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("test_hsn_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        init_database()
        ensure_system_ledgers()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        auth.session.login("admin", "admin-pass-1")

        SettingsDAO.save_shop_profile(
            shop_name="HSN TEST PHARMA",
            shop_address="MAIN ROAD, RAHURI",
            shop_gstin="27AABCU9603R1ZM",
            shop_state="MAHARASHTRA",
            shop_state_code="27",
        )
        SettingsDAO.set_gst_on_free_qty(False)

        self.unit_strip = UnitDAO.insert("STRIP")
        self.unit_bottle = UnitDAO.insert("BOTTLE")
        self.comp_a = CompanyDAO.insert("Cipla Ltd", "CIP")
        self.comp_b = CompanyDAO.insert("Sun Pharma", "SUN")
        self.sup_mh = SupplierDAO.insert(
            "MH DISTRIB", state="MAHARASHTRA", gstin="27ABCDE1234F1Z5"
        )
        self.sup_gj = SupplierDAO.insert(
            "GJ PHARMA", state="GUJARAT", gstin="24ABCDE1234F1Z8"
        )
        self.cust_b2b = CustomerDAO.insert(
            "CARE HOSPITAL", state="MAHARASHTRA", gstin="27PQRST5678L1Z3"
        )
        self.cust_b2c = CustomerDAO.insert(
            "WALKIN PATIENT", state="MAHARASHTRA", gstin=""
        )
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

        # Keep light theme isolated in temp dir
        theme_file = Path(self.tmp_dir.name) / "theme.json"
        p = mock.patch.object(theme, "_THEME_FILE", theme_file)
        p.start()
        self.addCleanup(p.stop)
        theme.theme_manager.set_mode("light", notify=False)

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    # ── 1. Schema & No Auto-Guessing ────────────────────────────────
    def test_01_schema_columns_exist_and_legacy_db_upgrade_never_guesses(self):
        conn = get_connection()
        try:
            for tbl in ("items", "purchase_invoice_items", "sales_invoice_items"):
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})")}
                self.assertIn("hsn_code", cols, f"{tbl} missing hsn_code column")
        finally:
            conn.close()

        # Simulate legacy database missing hsn_code on all 3 tables with existing items
        leg_db = _temp_db_path("test_hsn_legacy_")
        self.addCleanup(_cleanup_db, leg_db)
        src = sqlite3.connect(leg_db)
        src.executescript(
            """
            CREATE TABLE companies (id INTEGER PRIMARY KEY AUTOINCREMENT, company_name TEXT NOT NULL UNIQUE, short_name TEXT NOT NULL);
            CREATE TABLE units (id INTEGER PRIMARY KEY AUTOINCREMENT, unit_name TEXT NOT NULL UNIQUE);
            CREATE TABLE drugs (id INTEGER PRIMARY KEY AUTOINCREMENT, drug_name TEXT NOT NULL UNIQUE);
            CREATE TABLE doctors (id INTEGER PRIMARY KEY AUTOINCREMENT, doctor_name TEXT NOT NULL, city TEXT DEFAULT '', specialty TEXT DEFAULT '', phone_no TEXT DEFAULT '');
            CREATE TABLE suppliers (id INTEGER PRIMARY KEY AUTOINCREMENT, supplier_name TEXT NOT NULL UNIQUE, sales_tax_no TEXT DEFAULT '', vat_or_tin TEXT DEFAULT '', city TEXT DEFAULT '', contact_person TEXT DEFAULT '', contact_no TEXT DEFAULT '', address TEXT DEFAULT '', state TEXT DEFAULT '', discount REAL DEFAULT 0.0, credit_limit REAL DEFAULT 0.0, credit_period INTEGER DEFAULT 0, vat_tin TEXT DEFAULT '', opening_balance REAL DEFAULT 0.0);
            CREATE TABLE customers (id INTEGER PRIMARY KEY AUTOINCREMENT, customer_name TEXT NOT NULL UNIQUE, city TEXT DEFAULT '', contact_person TEXT DEFAULT '', contact_no TEXT DEFAULT '', address TEXT DEFAULT '', state TEXT DEFAULT '', discount REAL DEFAULT 0.0, credit_limit REAL DEFAULT 0.0, credit_period INTEGER DEFAULT 0, opening_balance REAL DEFAULT 0.0);
            CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, item_name TEXT NOT NULL, unit_id INTEGER, company_id INTEGER, pack_size TEXT DEFAULT '', tax_structure TEXT DEFAULT '', discount REAL DEFAULT 0.0, mrp REAL DEFAULT 0.0, rate REAL DEFAULT 0.0, reorder_stock_level INTEGER DEFAULT 0, scheduled TEXT DEFAULT '', location TEXT DEFAULT '', pathy TEXT DEFAULT '', dpco TEXT DEFAULT '', UNIQUE(item_name, unit_id));
            CREATE TABLE stock_batches (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, batch_no TEXT NOT NULL, expiry TEXT DEFAULT '', pack_size TEXT DEFAULT '', mrp REAL DEFAULT 0.0, purchase_rate REAL DEFAULT 0.0, net_rate REAL DEFAULT 0.0, stock_qty REAL DEFAULT 0.0, UNIQUE(item_id, batch_no));
            CREATE TABLE purchase_invoices (id INTEGER PRIMARY KEY AUTOINCREMENT, voucher_no TEXT NOT NULL UNIQUE, voucher_date TEXT NOT NULL, voucher_time TEXT DEFAULT '', purchase_type TEXT DEFAULT 'Credit', supplier_id INTEGER, invoice_no TEXT DEFAULT '', invoice_date TEXT DEFAULT '', invoice_net_amount REAL DEFAULT 0.0, bill_discount REAL DEFAULT 0.0, due_date TEXT DEFAULT '', total_amount REAL DEFAULT 0.0, gst_amount REAL DEFAULT 0.0, net_amount REAL DEFAULT 0.0);
            CREATE TABLE purchase_invoice_items (id INTEGER PRIMARY KEY AUTOINCREMENT, purchase_invoice_id INTEGER NOT NULL, item_id INTEGER NOT NULL, pack_size TEXT DEFAULT '', pay_qty REAL DEFAULT 0.0, free_qty REAL DEFAULT 0.0, batch_no TEXT DEFAULT '', expiry TEXT DEFAULT '', rate REAL DEFAULT 0.0, mrp REAL DEFAULT 0.0, discount REAL DEFAULT 0.0, gst_percent REAL DEFAULT 0.0, gst_amount REAL DEFAULT 0.0, amount REAL DEFAULT 0.0, purchase_rate REAL DEFAULT 0.0, net_rate REAL DEFAULT 0.0, pp REAL DEFAULT 0.0);
            CREATE TABLE sales_invoices (id INTEGER PRIMARY KEY AUTOINCREMENT, bill_no TEXT NOT NULL UNIQUE, sale_date TEXT NOT NULL, sale_time TEXT DEFAULT '', sale_type TEXT DEFAULT 'Cash', customer_id INTEGER, patient_name TEXT DEFAULT '', doctor_id INTEGER, discount REAL DEFAULT 0.0, paid_amount REAL DEFAULT 0.0, total_amount REAL DEFAULT 0.0, round_off REAL DEFAULT 0.0, net_amount REAL DEFAULT 0.0, remarks TEXT DEFAULT '');
            CREATE TABLE sales_invoice_items (id INTEGER PRIMARY KEY AUTOINCREMENT, sales_invoice_id INTEGER NOT NULL, item_id INTEGER NOT NULL, stock_batch_id INTEGER NOT NULL, pack_size TEXT DEFAULT '', location TEXT DEFAULT '', batch_no TEXT NOT NULL, expiry TEXT DEFAULT '', mrp REAL DEFAULT 0.0, sale_qty REAL DEFAULT 0.0, discount_amount REAL DEFAULT 0.0, amount REAL DEFAULT 0.0);
            CREATE TABLE credit_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, voucher_no TEXT NOT NULL UNIQUE, voucher_date TEXT NOT NULL, voucher_time TEXT DEFAULT '', cn_date TEXT DEFAULT '', cn_type TEXT DEFAULT 'Customer', customer_id INTEGER NOT NULL, total_amount REAL DEFAULT 0.0, ledger_amount REAL DEFAULT 0.0, remarks TEXT DEFAULT '');
            CREATE TABLE credit_note_items (id INTEGER PRIMARY KEY AUTOINCREMENT, credit_note_id INTEGER NOT NULL, item_id INTEGER NOT NULL, stock_batch_id INTEGER NOT NULL, batch_no TEXT NOT NULL, expiry TEXT DEFAULT '', pack_size TEXT DEFAULT '', rate REAL DEFAULT 0.0, mrp REAL DEFAULT 0.0, return_qty REAL DEFAULT 0.0, less_amount REAL DEFAULT 0.0, amount REAL DEFAULT 0.0, return_reason TEXT DEFAULT '', price_factor REAL DEFAULT 1.0);
            CREATE TABLE debit_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, voucher_no TEXT NOT NULL UNIQUE, voucher_date TEXT NOT NULL, voucher_time TEXT DEFAULT '', dn_date TEXT DEFAULT '', dn_type TEXT DEFAULT 'Supplier', supplier_id INTEGER NOT NULL, total_amount REAL DEFAULT 0.0, ledger_amount REAL DEFAULT 0.0, remarks TEXT DEFAULT '');
            CREATE TABLE debit_note_items (id INTEGER PRIMARY KEY AUTOINCREMENT, debit_note_id INTEGER NOT NULL, item_id INTEGER NOT NULL, stock_batch_id INTEGER NOT NULL, batch_no TEXT NOT NULL, expiry TEXT DEFAULT '', pack_size TEXT DEFAULT '', rate REAL DEFAULT 0.0, mrp REAL DEFAULT 0.0, return_qty REAL DEFAULT 0.0, less_amount REAL DEFAULT 0.0, amount REAL DEFAULT 0.0, return_reason TEXT DEFAULT '', price_factor REAL DEFAULT 1.0);
            INSERT INTO items (item_name, tax_structure) VALUES ('PARACETAMOL 650', '5');
            """
        )
        src.commit()
        src.close()

        os.environ["PHARMACY_DB"] = leg_db
        try:
            init_database()
            c2 = get_connection()
            try:
                for tbl in ("items", "purchase_invoice_items", "sales_invoice_items"):
                    cols = {r[1] for r in c2.execute(f"PRAGMA table_info({tbl})")}
                    self.assertIn("hsn_code", cols)
                row = c2.execute("SELECT hsn_code FROM items WHERE item_name='PARACETAMOL 650'").fetchone()
                self.assertEqual(row["hsn_code"], "")
            finally:
                c2.close()
        finally:
            os.environ["PHARMACY_DB"] = self.db_path

    # ── 2. Item Master Create / Edit & Validation ───────────────────
    def test_02_item_master_hsn_blank_allowed_and_numeric_cleaned(self):
        self.assertEqual(normalize_hsn_code("  3004 90 99 "), "30049099")
        self.assertEqual(validate_hsn_code("   "), "")
        self.assertEqual(validate_hsn_code(None), "")
        self.assertEqual(validate_hsn_code("3004"), "3004")

        for bad in ("123", "123456789", "3004A", "ABC"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_hsn_code(bad)

        # Create blank HSN via dialog -> saved as "" (never guessed)
        dlg1 = _ItemDialog()
        self.addCleanup(dlg1.deleteLater)
        dlg1._item_name_edit.setText("BLANK HSN ITEM")
        dlg1._unit_combo.setCurrentIndex(dlg1._unit_combo.findData(self.unit_strip))
        dlg1._hsn_code_edit.setText("   ")
        dlg1._on_save()
        self.assertTrue(dlg1.was_saved)
        item_blank = ItemDAO.get_by_id(dlg1.saved_item_id)
        self.assertEqual(item_blank["hsn_code"], "")

        # Create numeric HSN with spaces -> trimmed & cleaned cleanly
        dlg2 = _ItemDialog()
        self.addCleanup(dlg2.deleteLater)
        dlg2._item_name_edit.setText("DOLO 650")
        dlg2._unit_combo.setCurrentIndex(dlg2._unit_combo.findData(self.unit_strip))
        dlg2._hsn_code_edit.setText(" 300490 ")
        dlg2._on_save()
        self.assertTrue(dlg2.was_saved)
        item_hsn = ItemDAO.get_by_id(dlg2.saved_item_id)
        self.assertEqual(item_hsn["hsn_code"], "300490")

        # Edit existing item without touching HSN preserves HSN; invalid HSN warns & blocks
        dlg_edit = _ItemDialog(item=item_hsn)
        self.addCleanup(dlg_edit.deleteLater)
        self.assertEqual(dlg_edit._hsn_code_edit.text(), "300490")
        dlg_edit._hsn_code_edit.setText("12A")
        with mock.patch.object(QMessageBox, "warning") as warn_m:
            dlg_edit._on_save()
            warn_m.assert_called_once()
        self.assertFalse(dlg_edit.was_saved)

        dlg_edit._hsn_code_edit.setText("30049099")
        dlg_edit._on_save()
        self.assertTrue(dlg_edit.was_saved)
        self.assertEqual(ItemDAO.get_by_id(item_hsn["id"])["hsn_code"], "30049099")

        # Unrelated ItemDAO.update call without hsn_code keeps existing HSN
        ItemDAO.update(item_hsn["id"], item_name="DOLO 650", mrp=32.0)
        self.assertEqual(ItemDAO.get_by_id(item_hsn["id"])["hsn_code"], "30049099")

    # ── 3. Bulk Edit HSN in Item Master ─────────────────────────────
    def test_03_bulk_edit_hsn_updates_selected_only_and_allows_clear(self):
        i1 = ItemDAO.insert("BULK A", unit_id=self.unit_strip, tax_structure="5")
        i2 = ItemDAO.insert("BULK B", unit_id=self.unit_strip, tax_structure="12")
        i3 = ItemDAO.insert("BULK C", unit_id=self.unit_strip, tax_structure="18", hsn_code="30045010")

        page = ItemMasterPage()
        self.addCleanup(page.deleteLater)
        page.resize(1300, 700)
        page.show()
        app.processEvents()

        self.assertEqual(page._table.columnCount(), 10)
        self.assertEqual(page._table.horizontalHeaderItem(9).text(), "HSN Code")

        # Check BULK A and BULK B only
        for r in range(page._table.rowCount()):
            if page._table.item(r, 1).text() in ("BULK A", "BULK B"):
                page._table.item(r, 0).setCheckState(Qt.Checked)
        self.assertEqual(page._selected_count_lbl.text(), "2 selected")

        # Invalid HSN warns and changes nothing
        page._bulk_hsn_edit.setText("BAD1")
        with mock.patch.object(QMessageBox, "warning") as warn_m:
            page._on_bulk_assign_hsn()
            warn_m.assert_called_once()
        self.assertEqual(ItemDAO.get_by_id(i1)["hsn_code"], "")

        # Assign valid HSN to selected 2 items -> BULK C untouched
        page._bulk_hsn_edit.setText("30049099")
        with (
            mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes) as q_m,
            mock.patch.object(QMessageBox, "information", return_value=QMessageBox.Ok),
        ):
            page._on_bulk_assign_hsn()
            q_m.assert_called_once()
        app.processEvents()

        self.assertEqual(ItemDAO.get_by_id(i1)["hsn_code"], "30049099")
        self.assertEqual(ItemDAO.get_by_id(i2)["hsn_code"], "30049099")
        self.assertEqual(ItemDAO.get_by_id(i3)["hsn_code"], "30045010")

        # Clear HSN explicitly with blank input on BULK A only
        for r in range(page._table.rowCount()):
            if page._table.item(r, 1).text() == "BULK A":
                page._table.item(r, 0).setCheckState(Qt.Checked)
        page._bulk_hsn_edit.setText("")
        with (
            mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            mock.patch.object(QMessageBox, "information", return_value=QMessageBox.Ok),
        ):
            page._on_bulk_assign_hsn()
        app.processEvents()

        self.assertEqual(ItemDAO.get_by_id(i1)["hsn_code"], "")
        self.assertEqual(ItemDAO.get_by_id(i2)["hsn_code"], "30049099")
        self.assertEqual(ItemDAO.get_by_id(i3)["hsn_code"], "30045010")

    # ── 4. Purchase & Sale Lines Preserve HSN on Save & Edit ────────
    def test_04_purchase_and_sale_preserve_hsn_on_save_and_edit(self):
        item_with_hsn = ItemDAO.insert(
            item_name="AUGMENTIN 625",
            unit_id=self.unit_strip,
            company_id=self.comp_a,
            pack_size="10",
            tax_structure="12",
            hsn_code="300410",
            rate=100.0,
            mrp=160.0,
        )
        item_blank_hsn = ItemDAO.insert(
            item_name="HERBAL TONIC",
            unit_id=self.unit_bottle,
            company_id=self.comp_b,
            pack_size="1",
            tax_structure="5",
            hsn_code="",
            rate=80.0,
            mrp=120.0,
        )

        # Purchase UI save preserves item HSN & blank HSN, and keeps layout/PP% intact
        pdlg = _InvoiceDialog()
        self.addCleanup(pdlg.close)
        pdlg.supplier_combo.setCurrentIndex(pdlg.supplier_combo.findData(self.sup_mh))
        pdlg.invoice_no_edit.setText("INV-HSN-1")

        # Line 1: Augmentin (HSN 300410)
        bar = pdlg._entry_bar
        bar.item_combo.setCurrentIndex(bar.item_combo.findData(item_with_hsn))
        bar.pay_qty_edit.setText("5")
        bar.batch_edit.setText("AUG-B1")
        bar.expiry_edit.setText("31-12-2029")
        bar.rate_edit.setText("100.00")
        bar.mrp_edit.setText("160.00")
        pdlg._on_add_item()

        # Line 2: Herbal Tonic (blank HSN)
        bar.item_combo.setCurrentIndex(bar.item_combo.findData(item_blank_hsn))
        bar.pay_qty_edit.setText("2")
        bar.batch_edit.setText("HRB-B1")
        bar.expiry_edit.setText("31-12-2029")
        bar.rate_edit.setText("80.00")
        bar.mrp_edit.setText("120.00")
        pdlg._on_add_item()

        pdlg._on_save()
        self.assertTrue(pdlg.was_saved)

        p_invs = PurchaseDAO.get_all()
        self.assertEqual(len(p_invs), 1)
        p_id = p_invs[0]["id"]
        p_items = PurchaseDAO.get_invoice_items(p_id)
        self.assertEqual([it["hsn_code"] for it in p_items], ["300410", ""])

        # Change master HSN later; re-editing purchase in UI preserves line HSN
        ItemDAO.update(item_with_hsn, item_name="AUGMENTIN 625", unit_id=self.unit_strip, hsn_code="30049999")
        pdlg_edit = _InvoiceDialog(invoice=PurchaseDAO.get_by_id(p_id))
        self.addCleanup(pdlg_edit.close)
        pdlg_edit._on_save()
        self.assertTrue(pdlg_edit.was_saved)
        self.assertEqual(
            [it["hsn_code"] for it in PurchaseDAO.get_invoice_items(p_id)],
            ["300410", ""],
        )

        # Explicit line override in DAO
        PurchaseDAO.update_invoice(
            invoice_id=p_id,
            voucher_no=p_invs[0]["voucher_no"],
            voucher_date=p_invs[0]["voucher_date"],
            voucher_time=p_invs[0]["voucher_time"],
            purchase_type="Credit",
            supplier_id=self.sup_mh,
            invoice_no="INV-HSN-1",
            invoice_date=p_invs[0]["invoice_date"],
            invoice_net_amount=p_invs[0]["invoice_net_amount"],
            bill_discount=0.0,
            due_date=p_invs[0]["due_date"],
            total_amount=p_invs[0]["total_amount"],
            gst_amount=p_invs[0]["gst_amount"],
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=p_invs[0]["net_amount"],
            remarks="",
            items=[
                {**p_items[0], "hsn_code": "30041099"},
                {**p_items[1], "hsn_code": ""},
            ],
        )
        self.assertEqual(
            [it["hsn_code"] for it in PurchaseDAO.get_invoice_items(p_id)],
            ["30041099", ""],
        )

        # Counter Sale UI save & edit preserve HSN (and Counter Sale entry bar width/order intact)
        with mock.patch.multiple(
            QMessageBox,
            warning=mock.DEFAULT,
            information=mock.DEFAULT,
            critical=mock.DEFAULT,
            question=mock.DEFAULT,
        ) as qmb_mocks:
            qmb_mocks["question"].return_value = QMessageBox.StandardButton.Yes
            page = CounterSalePage()
            self.addCleanup(page.close)
            self.addCleanup(page.deleteLater)
            page.resize(1366, 768)
            page.show()
            app.processEvents()
            panel = page._sale_panel
            panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(self.cust_b2c))
            cs_bar = panel._entry_bar

            cs_bar.item_combo.setCurrentIndex(cs_bar.item_combo.findData(item_with_hsn))
            app.processEvents()
            cs_bar.batch_combo.setCurrentIndex(0)
            cs_bar.qty_edit.setText("5")
            cs_bar.add_btn.click()
            app.processEvents()

            cs_bar.item_combo.setCurrentIndex(cs_bar.item_combo.findData(item_blank_hsn))
            app.processEvents()
            cs_bar.batch_combo.setCurrentIndex(0)
            cs_bar.qty_edit.setText("1")
            cs_bar.add_btn.click()
            app.processEvents()

            dlg = SalesBillReviewDialog(panel, page)
            self.addCleanup(dlg.reject)
            dlg.show()
            app.processEvents()
            dlg._panel.patient_name_edit.setText("RAJU PATIL")
            dlg._on_final_save()
            app.processEvents()

            s_invs = SalesDAO.get_all()
            self.assertEqual(len(s_invs), 1)
            s_id = s_invs[0]["id"]
            s_items = SalesDAO.get_invoice_items(s_id)
            self.assertEqual([it["hsn_code"] for it in s_items], ["30049999", ""])

            # Edit via Counter Sale panel preserves stored line HSN even if master changes again
            ItemDAO.update(item_with_hsn, item_name="AUGMENTIN 625", unit_id=self.unit_strip, hsn_code="")
            edit_page = CounterSalePage()
            self.addCleanup(edit_page.close)
            self.addCleanup(edit_page.deleteLater)
            edit_panel = edit_page._sale_panel
            edit_panel.load_invoice(SalesDAO.get_by_id(s_id))
            edit_panel._in_review_popup = True
            edit_panel._on_save()
            self.assertEqual(
                [it["hsn_code"] for it in SalesDAO.get_invoice_items(s_id)],
                ["30049999", ""],
            )

    # ── 5. GST Report HSN Summary Tab + Filters + Export ────────────
    def test_05_gst_report_hsn_summary_aggregation_filters_ui_and_exports(self):
        item_a1 = ItemDAO.insert(
            item_name="DOLO 650",
            unit_id=self.unit_strip,
            company_id=self.comp_a,
            pack_size="10",
            tax_structure="5",
            hsn_code="300490",
            rate=20.0,
            mrp=30.0,
        )
        item_a2 = ItemDAO.insert(
            item_name="CROCIN 650",
            unit_id=self.unit_strip,
            company_id=self.comp_a,
            pack_size="10",
            tax_structure="5",
            hsn_code="300490",
            rate=20.0,
            mrp=30.0,
        )
        item_b = ItemDAO.insert(
            item_name="CALPOL SYRUP",
            unit_id=self.unit_bottle,
            company_id=self.comp_b,
            pack_size="1",
            tax_structure="12",
            hsn_code="300420",
            rate=100.0,
            mrp=112.0,
        )
        item_blank = ItemDAO.insert(
            item_name="BANDAGE ROLL",
            unit_id=self.unit_strip,
            company_id=self.comp_b,
            pack_size="1",
            tax_structure="18",
            hsn_code="",
            rate=50.0,
            mrp=118.0,
        )

        # Purchase 1 (MH intra-state): item_a1 (qty 10, taxable 200, 5% -> CGST 5 + SGST 5) + item_a2 (qty 5, taxable 100, 5% -> CGST 2.5 + SGST 2.5)
        PurchaseDAO.insert_invoice(
            voucher_no="PV-H1",
            voucher_date="2026-05-01",
            voucher_time="10:00",
            purchase_type="Credit",
            supplier_id=self.sup_mh,
            invoice_no="MH-1",
            invoice_date="2026-05-01",
            invoice_net_amount=315.0,
            bill_discount=0.0,
            due_date="",
            total_amount=300.0,
            gst_amount=15.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=315.0,
            remarks="",
            items=[
                {
                    "item_id": item_a1, "pack_size": "10", "pay_qty": 10.0, "free_qty": 0.0,
                    "batch_no": "B1", "expiry": "12/28", "rate": 20.0, "mrp": 30.0,
                    "discount": 0.0, "gst_percent": 5.0, "gst_amount": 10.0, "amount": 200.0,
                    "purchase_rate": 21.0, "net_rate": 21.0, "pp": 20.0,
                },
                {
                    "item_id": item_a2, "pack_size": "10", "pay_qty": 5.0, "free_qty": 0.0,
                    "batch_no": "B2", "expiry": "12/28", "rate": 20.0, "mrp": 30.0,
                    "discount": 0.0, "gst_percent": 5.0, "gst_amount": 5.0, "amount": 100.0,
                    "purchase_rate": 21.0, "net_rate": 21.0, "pp": 20.0,
                },
            ],
        )

        # Purchase 2 (GJ inter-state): item_b (qty 2, taxable 200, 12% -> IGST 24) + item_blank (qty 4, taxable 200, 18% -> IGST 36)
        PurchaseDAO.insert_invoice(
            voucher_no="PV-H2",
            voucher_date="2026-05-02",
            voucher_time="11:00",
            purchase_type="Credit",
            supplier_id=self.sup_gj,
            invoice_no="GJ-2",
            invoice_date="2026-05-02",
            invoice_net_amount=460.0,
            bill_discount=0.0,
            due_date="",
            total_amount=400.0,
            gst_amount=60.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=460.0,
            remarks="",
            items=[
                {
                    "item_id": item_b, "pack_size": "1", "pay_qty": 2.0, "free_qty": 0.0,
                    "batch_no": "B3", "expiry": "12/28", "rate": 100.0, "mrp": 112.0,
                    "discount": 0.0, "gst_percent": 12.0, "gst_amount": 24.0, "amount": 200.0,
                    "purchase_rate": 112.0, "net_rate": 112.0, "pp": 0.0,
                },
                {
                    "item_id": item_blank, "pack_size": "1", "pay_qty": 4.0, "free_qty": 0.0,
                    "batch_no": "B4", "expiry": "12/28", "rate": 50.0, "mrp": 118.0,
                    "discount": 0.0, "gst_percent": 18.0, "gst_amount": 36.0, "amount": 200.0,
                    "purchase_rate": 59.0, "net_rate": 59.0, "pp": 100.0,
                },
            ],
        )

        conn = get_connection()
        try:
            batches = {
                int(r["item_id"]): int(r["id"])
                for r in conn.execute("SELECT id, item_id FROM stock_batches").fetchall()
            }
        finally:
            conn.close()

        # Sales (MH): Dolo qty 5 (amount 15 -> 14.29 + 0.36 + 0.35), Crocin qty 10 (amount 30 -> 28.57 + 0.72 + 0.71)
        # Sales (MH): Calpol qty 1 (amount 112 -> 100.00 + 6.00 + 6.00), Bandage qty 1 (amount 118 -> 100.00 + 9.00 + 9.00)
        SalesDAO.insert_invoice(
            bill_no="S-H1",
            sale_date="2026-05-05",
            sale_time="12:00",
            sale_type="Cash",
            customer_id=self.cust_b2b,
            patient_name="Ward 1",
            doctor_id=None,
            discount=0.0,
            paid_amount=275.0,
            total_amount=275.0,
            round_off=0.0,
            net_amount=275.0,
            remarks="",
            items=[
                {
                    "item_id": item_a1, "stock_batch_id": batches[item_a1],
                    "pack_size": "10", "location": "", "batch_no": "B1", "expiry": "12/28",
                    "mrp": 30.0, "sale_qty": 5.0, "discount_amount": 0.0, "amount": 15.0,
                },
                {
                    "item_id": item_a2, "stock_batch_id": batches[item_a2],
                    "pack_size": "10", "location": "", "batch_no": "B2", "expiry": "12/28",
                    "mrp": 30.0, "sale_qty": 10.0, "discount_amount": 0.0, "amount": 30.0,
                },
                {
                    "item_id": item_b, "stock_batch_id": batches[item_b],
                    "pack_size": "1", "location": "", "batch_no": "B3", "expiry": "12/28",
                    "mrp": 112.0, "sale_qty": 1.0, "discount_amount": 0.0, "amount": 112.0,
                },
                {
                    "item_id": item_blank, "stock_batch_id": batches[item_blank],
                    "pack_size": "1", "location": "", "batch_no": "B4", "expiry": "12/28",
                    "mrp": 118.0, "sale_qty": 1.0, "discount_amount": 0.0, "amount": 118.0,
                },
            ],
        )

        rep = GSTReportDAO.get_full_gst_report(from_date="2026-05-01", to_date="2026-05-31")
        hsn = rep["hsn_summary"]
        rows_by_key = {(r["type"], r["hsn_display"]): r for r in hsn["rows"]}

        # Sales HSN 300490 combines Dolo + Crocin
        s_300490 = rows_by_key[("Sales", "300490")]
        self.assertEqual(s_300490["total_qty"], 15.0)
        self.assertEqual(s_300490["taxable_amount"], 42.86)
        self.assertEqual(s_300490["cgst_amount"], 1.08)
        self.assertEqual(s_300490["sgst_amount"], 1.06)
        self.assertEqual(s_300490["igst_amount"], 0.0)
        self.assertEqual(s_300490["total_gst"], 2.14)

        # Sales blank HSN shows as "Unassigned"
        s_unassigned = rows_by_key[("Sales", "Unassigned")]
        self.assertEqual(s_unassigned["total_qty"], 1.0)
        self.assertEqual(s_unassigned["taxable_amount"], 100.0)
        self.assertEqual(s_unassigned["cgst_amount"], 9.0)
        self.assertEqual(s_unassigned["sgst_amount"], 9.0)
        self.assertEqual(s_unassigned["total_gst"], 18.0)

        # Purchase HSN 300490 combines item_a1 + item_a2
        p_300490 = rows_by_key[("Purchase", "300490")]
        self.assertEqual(p_300490["total_qty"], 15.0)
        self.assertEqual(p_300490["taxable_amount"], 300.0)
        self.assertEqual(p_300490["cgst_amount"], 7.5)
        self.assertEqual(p_300490["sgst_amount"], 7.5)
        self.assertEqual(p_300490["total_gst"], 15.0)

        # Purchase HSN 300420 (GJ IGST)
        p_300420 = rows_by_key[("Purchase", "300420")]
        self.assertEqual(p_300420["total_qty"], 2.0)
        self.assertEqual(p_300420["taxable_amount"], 200.0)
        self.assertEqual(p_300420["igst_amount"], 24.0)
        self.assertEqual(p_300420["total_gst"], 24.0)

        # Purchase blank HSN
        p_unassigned = rows_by_key[("Purchase", "Unassigned")]
        self.assertEqual(p_unassigned["total_qty"], 4.0)
        self.assertEqual(p_unassigned["taxable_amount"], 200.0)
        self.assertEqual(p_unassigned["igst_amount"], 36.0)

        # Respect active filters (e.g., supplier_id = sup_gj -> only Purchase GJ rows)
        hsn_gj = GSTReportDAO.get_hsn_summary(supplier_id=self.sup_gj)
        self.assertEqual(len(hsn_gj["rows"]), 2)
        self.assertTrue(all(r["type"] == "Purchase" for r in hsn_gj["rows"]))
        self.assertEqual(hsn_gj["totals"]["taxable_amount"], 400.0)
        self.assertEqual(hsn_gj["totals"]["igst_amount"], 60.0)

        # UI tab "HSN Summary" populates accurately
        page = GSTReportPage()
        self.addCleanup(page.close)
        page.resize(1366, 768)
        page.show()
        app.processEvents()
        self.assertEqual(page._tabs.count(), 5)
        self.assertEqual(page._tabs.tabText(4), "HSN Summary")
        self.assertEqual(page._hsn_table.rowCount(), 6)

        # Excel & CSV exports include HSN Summary
        xlsx_path = os.path.join(self.tmp_dir.name, "gst_hsn.xlsx")
        csv_path = os.path.join(self.tmp_dir.name, "gst_hsn.csv")
        GSTReportDAO.export_gst_report_excel(rep, xlsx_path)
        GSTReportDAO.export_gst_report_csv(rep, csv_path)

        wb = openpyxl.load_workbook(xlsx_path, data_only=True)
        self.assertIn("HSN Summary", wb.sheetnames)
        ws_hsn = wb["HSN Summary"]
        hsn_cells = [
            str(c) for row in ws_hsn.iter_rows(values_only=True) for c in row if c is not None
        ]
        self.assertIn("300490", hsn_cells)
        self.assertIn("300420", hsn_cells)
        self.assertIn("Unassigned", hsn_cells)
        wb.close()

        with open(csv_path, encoding="utf-8-sig") as fh:
            flat_csv = fh.read()
        self.assertIn("HSN SUMMARY", flat_csv)
        self.assertIn("300490", flat_csv)
        self.assertIn("Unassigned", flat_csv)

    @unittest.skipUnless(os.path.isfile(PROD_DB), "data/pharmacy.db not available")
    def test_06_prod_db_copy_upgrade_leaves_existing_items_hsn_blank(self):
        copy_path = _temp_db_path("test_hsn_prod_copy_")
        self.addCleanup(_cleanup_db, copy_path)
        shutil.copy2(PROD_DB, copy_path)

        os.environ["PHARMACY_DB"] = copy_path
        init_database()
        conn = get_connection()
        try:
            non_blank_items = conn.execute(
                "SELECT COUNT(*) FROM items WHERE TRIM(COALESCE(hsn_code, '')) <> ''"
            ).fetchone()[0]
            non_blank_pii = conn.execute(
                "SELECT COUNT(*) FROM purchase_invoice_items WHERE TRIM(COALESCE(hsn_code, '')) <> ''"
            ).fetchone()[0]
            non_blank_sii = conn.execute(
                "SELECT COUNT(*) FROM sales_invoice_items WHERE TRIM(COALESCE(hsn_code, '')) <> ''"
            ).fetchone()[0]
            self.assertEqual(non_blank_items, 0)
            self.assertEqual(non_blank_pii, 0)
            self.assertEqual(non_blank_sii, 0)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
