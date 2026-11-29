"""Comprehensive tests for duplicate medicine name + unit identification and Batch 2157 SQL export.

All tests operate exclusively on isolated temporary SQLite databases.
Production data/pharmacy.db is never modified.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _REPO_ROOT)

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QMessageBox


class TestDuplicateMedicineIdentification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="test_dup_med_")
        cls._test_db = os.path.join(cls._tmpdir, "isolated_pharmacy.db")
        cls._prev_env = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = cls._test_db

        cls.app = QApplication.instance() or QApplication(sys.argv)

        from database.connection import init_database
        from database.account_roles import ensure_system_ledgers
        from database.hold_bill_dao import ensure_hold_tables
        from database import auth, financial_year

        init_database()
        ensure_hold_tables()
        ensure_system_ledgers()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()

    @classmethod
    def tearDownClass(cls):
        if cls._prev_env is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = cls._prev_env
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        self._msg_patch = mock.patch.multiple(
            QMessageBox,
            warning=mock.DEFAULT,
            information=mock.DEFAULT,
            critical=mock.DEFAULT,
            question=mock.MagicMock(return_value=QMessageBox.Yes),
        )
        self._msg_patch.start()
        self.addCleanup(self._msg_patch.stop)

        from database.connection import get_connection
        conn = get_connection()
        try:
            for tbl in [
                "ledger_transactions",
                "sales_invoice_items", "sales_invoices",
                "purchase_invoice_items", "purchase_invoices",
                "credit_note_items", "credit_notes",
                "debit_note_items", "debit_notes",
                "stock_adjustments", "stock_batches",
                "item_ingredients", "item_opening_balances",
                "items", "units", "companies", "suppliers", "customers", "doctors",
            ]:
                conn.execute(f"DELETE FROM {tbl}")
            conn.commit()
        finally:
            conn.close()

        from database.unit_dao import UnitDAO
        from database.company_dao import CompanyDAO
        from database.supplier_dao import SupplierDAO
        from database.customer_dao import CustomerDAO
        from database.item_dao import ItemDAO

        self.unit_tab_id = UnitDAO.insert("TABLET")
        self.unit_gel_id = UnitDAO.insert("GEL")
        self.unit_syr_id = UnitDAO.insert("SYRUP")
        self.comp1_id = CompanyDAO.insert("ALPHA LABS", "ALP")
        self.comp2_id = CompanyDAO.insert("BETA PHARMA", "BET")

        self.sup_id = SupplierDAO.insert("PRIME SUPPLIER")
        self.cust_id = CustomerDAO.insert("WALKIN")

        conn = get_connection()
        try:
            conn.execute("INSERT INTO doctors (doctor_name) VALUES ('DR. SELF')")
            self.doc_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit()
        finally:
            conn.close()

        self.item_tab_id = ItemDAO.insert(
            item_name="POWERGECK",
            unit_id=self.unit_tab_id,
            company_id=self.comp1_id,
            pack_size="10",
            tax_structure="12",
            discount=0.0,
            mrp=120.0,
            rate=85.0,
            reorder_stock_level=10,
            scheduled="",
            location="R1",
            pathy="ALLOPATHIC",
            dpco="N",
        )
        self.item_gel_id = ItemDAO.insert(
            item_name="POWERGECK",
            unit_id=self.unit_gel_id,
            company_id=self.comp2_id,
            pack_size="1",
            tax_structure="12",
            discount=0.0,
            mrp=95.0,
            rate=68.0,
            reorder_stock_level=5,
            scheduled="",
            location="R2",
            pathy="ALLOPATHIC",
            dpco="N",
        )
        self.item_single_id = ItemDAO.insert(
            item_name="UNIQUEMED",
            unit_id=self.unit_tab_id,
            company_id=self.comp1_id,
            pack_size="10",
            tax_structure="12",
            discount=0.0,
            mrp=50.0,
            rate=35.0,
            reorder_stock_level=5,
            scheduled="",
            location="R3",
            pathy="ALLOPATHIC",
            dpco="N",
        )

    def _seed_two_formulation_transactions(self):
        from database.purchase_dao import PurchaseDAO
        from database.sales_dao import SalesDAO
        from database.credit_note_dao import CreditNoteDAO
        from database.debit_note_dao import DebitNoteDAO
        from database.stock_adjustment_dao import StockAdjustmentDAO

        today_str = date.today().strftime("%Y-%m-%d")
        PurchaseDAO.insert_invoice(
            voucher_no="P-1",
            voucher_date=today_str,
            voucher_time="10:00",
            purchase_type="Credit",
            supplier_id=self.sup_id,
            invoice_no="INV-PG-1",
            invoice_date=today_str,
            invoice_net_amount=680.0,
            bill_discount=0.0,
            due_date=today_str,
            total_amount=680.0,
            gst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=680.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_tab_id,
                    "pack_size": "10",
                    "pay_qty": 5.0,
                    "free_qty": 0.0,
                    "batch_no": "PGT-01",
                    "expiry": "2028-12-31",
                    "rate": 85.0,
                    "mrp": 120.0,
                    "discount": 0.0,
                    "gst_percent": 0.0,
                    "gst_amount": 0.0,
                    "amount": 425.0,
                    "purchase_rate": 85.0,
                    "net_rate": 85.0,
                    "pp": 85.0,
                },
                {
                    "item_id": self.item_gel_id,
                    "pack_size": "1",
                    "pay_qty": 20.0,
                    "free_qty": 0.0,
                    "batch_no": "PGG-01",
                    "expiry": "2028-10-31",
                    "rate": 68.0,
                    "mrp": 95.0,
                    "discount": 0.0,
                    "gst_percent": 0.0,
                    "gst_amount": 0.0,
                    "amount": 1360.0,
                    "purchase_rate": 68.0,
                    "net_rate": 68.0,
                    "pp": 68.0,
                },
            ],
        )

        tab_batches = SalesDAO.get_stock_batches_for_item(self.item_tab_id)
        gel_batches = SalesDAO.get_stock_batches_for_item(self.item_gel_id)
        self.assertEqual([b["batch_no"] for b in tab_batches], ["PGT-01"])
        self.assertEqual([b["batch_no"] for b in gel_batches], ["PGG-01"])
        b_tab = tab_batches[0]
        b_gel = gel_batches[0]
        self.assertEqual(float(b_tab["stock_qty"]), 50.0)
        self.assertEqual(float(b_gel["stock_qty"]), 20.0)

        SalesDAO.insert_invoice(
            bill_no=None,
            sale_date=today_str,
            sale_time="11:00",
            sale_type="Cash",
            customer_id=self.cust_id,
            patient_name="Pat A",
            doctor_id=self.doc_id,
            discount=0.0,
            paid_amount=333.0,
            total_amount=333.0,
            round_off=0.0,
            net_amount=333.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_tab_id,
                    "stock_batch_id": b_tab["id"],
                    "pack_size": "10",
                    "location": "R1",
                    "batch_no": "PGT-01",
                    "expiry": "2028-12-31",
                    "mrp": 120.0,
                    "sale_qty": 4.0,
                    "discount_amount": 0.0,
                    "amount": 48.0,
                },
                {
                    "item_id": self.item_gel_id,
                    "stock_batch_id": b_gel["id"],
                    "pack_size": "1",
                    "location": "R2",
                    "batch_no": "PGG-01",
                    "expiry": "2028-10-31",
                    "mrp": 95.0,
                    "sale_qty": 3.0,
                    "discount_amount": 0.0,
                    "amount": 285.0,
                },
            ],
        )

        # Credit Note (+2 loose units back on GEL only)
        CreditNoteDAO.insert_credit_note(
            header={
                "voucher_no": "CN-1",
                "voucher_date": today_str,
                "voucher_time": "12:00",
                "cn_date": today_str,
                "cn_type": "Customer",
                "customer_id": self.cust_id,
                "total_amount": 190.0,
                "add_to_ledger": False,
                "remarks": "",
            },
            items=[
                {
                    "item_id": self.item_gel_id,
                    "stock_batch_id": b_gel["id"],
                    "batch_no": "PGG-01",
                    "expiry": "2028-10-31",
                    "pack_size": "1",
                    "rate": 95.0,
                    "mrp": 95.0,
                    "return_qty": 2.0,
                    "less_amount": 0.0,
                    "amount": 190.0,
                    "return_reason": "Sales Return",
                    "price_factor": 1.0,
                }
            ],
        )

        # Debit Note (-5 loose units returned to supplier on TABLET only)
        DebitNoteDAO.insert_debit_note(
            header={
                "voucher_no": "DN-1",
                "voucher_date": today_str,
                "voucher_time": "13:00",
                "dn_date": today_str,
                "dn_type": "Supplier",
                "supplier_id": self.sup_id,
                "total_amount": 42.5,
                "add_to_ledger": False,
                "remarks": "",
            },
            items=[
                {
                    "item_id": self.item_tab_id,
                    "stock_batch_id": b_tab["id"],
                    "batch_no": "PGT-01",
                    "expiry": "2028-12-31",
                    "pack_size": "10",
                    "rate": 85.0,
                    "mrp": 120.0,
                    "return_qty": 5.0,
                    "free_qty": 0.0,
                    "less_amount": 0.0,
                    "amount": 42.5,
                    "return_reason": "Purchase Return",
                    "price_factor": 1.0,
                    "is_pack_qty": False,
                }
            ],
        )

        # Stock Adjustment (+6 loose units on GEL only -> 19 + 6 = 25)
        StockAdjustmentDAO.record_adjustment(
            item_id=self.item_gel_id,
            stock_batch_id=b_gel["id"],
            adjusted_qty=6.0,
            reason="Physical count",
            user_name="tester",
        )
        return b_tab["id"], b_gel["id"], today_str

    def test_01_item_master_allows_same_name_across_units_and_blocks_exact_dup(self):
        """Item Master distinguishes same item_name by unit_id and DAO avoids ambiguous collapse."""
        from database.item_dao import ItemDAO
        from screens.item_master import _ItemDialog

        self.assertNotEqual(self.item_tab_id, self.item_gel_id)
        self.assertTrue(ItemDAO.name_exists("POWERGECK", self.unit_tab_id))
        self.assertTrue(ItemDAO.name_exists("POWERGECK", self.unit_gel_id))
        self.assertFalse(ItemDAO.name_exists("POWERGECK", self.unit_syr_id))

        with self.assertRaises(sqlite3.IntegrityError):
            ItemDAO.insert(
                item_name="POWERGECK",
                unit_id=self.unit_tab_id,
                company_id=self.comp1_id,
                pack_size="10",
                tax_structure="12",
            )

        all_pg = ItemDAO.find_all_by_name("POWERGECK")
        self.assertEqual([r["id"] for r in all_pg], [self.item_tab_id, self.item_gel_id])

        # Ambiguous bare lookup never returns wrong formulation
        self.assertIsNone(ItemDAO.find_by_name("POWERGECK"))
        # Unit-qualified lookup returns exact item_id
        self.assertEqual(ItemDAO.find_by_name("POWERGECK (TABLET)")["id"], self.item_tab_id)
        self.assertEqual(ItemDAO.find_by_name("POWERGECK (GEL)")["id"], self.item_gel_id)
        # Single unambiguous base name still resolves
        self.assertEqual(ItemDAO.find_by_name("UNIQUEMED")["id"], self.item_single_id)

        # New Item dialog splits 'NAME (UNIT)' and preselects unit when unit is valid
        dlg = _ItemDialog(initial_name="NEWMED (GEL)")
        self.assertEqual(dlg._item_name_edit.text(), "NEWMED")
        self.assertEqual(dlg._unit_combo.currentText(), "GEL")
        dlg.close()

    def test_02_autocomplete_and_keyboard_resolution_never_collapse_formulations(self):
        """Counter Sale, Purchase, Credit Note, Debit Note, Stock Adj keep Tablet & Gel separate."""
        from screens.counter_sale import _ItemEntryBar as SaleBar
        from screens.purchase_invoice import _ItemEntryBar as PurBar
        from screens.credit_note import _ItemEntryBar as CreditBar
        from screens.debit_note import _ItemEntryBar as DebitBar
        from screens.stock_adjustment_dialog import StockAdjustmentDialog

        # 1. Counter Sale
        sbar = SaleBar(two_row=True)
        sbar.load_items()
        s_idx_tab = sbar.item_combo.findData(self.item_tab_id)
        s_idx_gel = sbar.item_combo.findData(self.item_gel_id)
        self.assertGreaterEqual(s_idx_tab, 0)
        self.assertGreaterEqual(s_idx_gel, 0)
        self.assertNotEqual(s_idx_tab, s_idx_gel)
        self.assertEqual(sbar.item_combo.itemText(s_idx_tab), "POWERGECK (TABLET)")
        self.assertEqual(sbar.item_combo.itemText(s_idx_gel), "POWERGECK (GEL)")

        # Typing ambiguous bare 'POWERGECK' must NOT silently select Tablet or open New Item dialog
        self.assertEqual(sbar.item_combo.findText("POWERGECK"), -1)
        sbar.item_combo.setEditText("POWERGECK")
        with mock.patch.object(sbar, "_open_new_item_popup") as new_popup:
            handled = sbar._on_item_field_tab_pressed()
            self.assertTrue(handled)
            new_popup.assert_not_called()
        self.assertIsNone(sbar.get_selected_item())

        # Single-unit item still resolves on bare name + Tab
        sbar.item_combo.setEditText("UNIQUEMED")
        self.assertTrue(sbar._on_item_field_tab_pressed())
        self.assertEqual(sbar.get_selected_item()["id"], self.item_single_id)

        # Selecting Gel explicitly resolves Gel ID
        sbar.item_combo.setCurrentIndex(s_idx_gel)
        self.assertEqual(sbar.get_selected_item()["id"], self.item_gel_id)
        sbar.close()

        # 2. SearchableComboBox screens: Purchase, Credit Note, Debit Note, Stock Adjustment
        for cls_widget, loader in (
            (PurBar, "_load_items"),
            (CreditBar, "load_items"),
            (DebitBar, "load_items"),
            (StockAdjustmentDialog, "_load_items"),
        ):
            w = cls_widget()
            getattr(w, loader)()
            combo = w.item_combo
            self.assertGreaterEqual(combo.findData(self.item_tab_id), 0)
            self.assertGreaterEqual(combo.findData(self.item_gel_id), 0)
            self.assertEqual(combo._find_matching_index("POWERGECK"), -1)
            self.assertTrue(combo._is_ambiguous_text("POWERGECK"))
            combo.lineEdit().setText("POWERGECK")
            self.assertIsNone(combo.currentData())

            combo.set_selected_id(self.item_gel_id)
            self.assertTrue(
                combo.currentText().startswith("POWERGECK (GEL)"),
                f"Expected POWERGECK (GEL) display for {cls_widget.__name__}, got {combo.currentText()!r}",
            )
            self.assertEqual(combo.currentData(), self.item_gel_id)
            w.close()

        # Verify Purchase Invoice Tab on ambiguous 'POWERGECK' keeps user on item_combo without silent Tablet selection
        pbar = PurBar()
        pbar._load_items()
        pbar.item_combo.lineEdit().setText("POWERGECK")
        with mock.patch.object(pbar, "_open_new_item_popup") as p_new_popup:
            handled = pbar._on_item_field_tab_pressed()
            self.assertTrue(handled)
            p_new_popup.assert_not_called()
        self.assertIsNone(pbar.item_combo.currentData())
        pbar.close()

    def test_03_stock_transactions_and_duplicate_sales_stay_isolated(self):
        """Batches, sales, purchases, credit/debit notes, adjustments, and duplicate sales isolate by item_id."""
        b_tab_id, b_gel_id, _today_str = self._seed_two_formulation_transactions()

        from database.sales_dao import SalesDAO
        from database.duplicate_sales_dao import DuplicateSalesDAO

        # Tablet: 50 bought - 4 sold - 5 DN return = 41
        # Gel:    20 bought - 3 sold + 2 CN return + 6 adjustment = 25
        self.assertEqual(float(SalesDAO.get_batch_by_id(b_tab_id)["stock_qty"]), 41.0)
        self.assertEqual(float(SalesDAO.get_batch_by_id(b_gel_id)["stock_qty"]), 25.0)
        self.assertEqual(float(SalesDAO.get_total_stock_for_item(self.item_tab_id)), 41.0)
        self.assertEqual(float(SalesDAO.get_total_stock_for_item(self.item_gel_id)), 25.0)

        # Duplicate Sales DAO disambiguation
        sug = DuplicateSalesDAO.get_item_name_suggestions("POWERGECK")
        self.assertIn("POWERGECK (TABLET)", sug)
        self.assertIn("POWERGECK (GEL)", sug)
        self.assertEqual(DuplicateSalesDAO.get_item_batch_suggestions("POWERGECK"), [])
        gel_batches = DuplicateSalesDAO.get_item_batch_suggestions("POWERGECK (GEL)")
        self.assertEqual([b["batch_no"] for b in gel_batches], ["PGG-01"])
        self.assertEqual(DuplicateSalesDAO.get_item_master_unit_and_comp("POWERGECK (GEL)"), ("GEL", "BET"))
        self.assertEqual(DuplicateSalesDAO.get_item_master_unit_and_comp("POWERGECK (TABLET)"), ("TABLET", "ALP"))
        self.assertIsNone(DuplicateSalesDAO.get_batch_details("POWERGECK (TABLET)", "PGG-01"))
        self.assertIsNotNone(DuplicateSalesDAO.get_batch_details("POWERGECK (GEL)", "PGG-01"))

    def test_04_reports_and_filters_never_combine_duplicate_names(self):
        """Purchase, Sales, Stock, and Expiry reports distinguish POWERGECK (TABLET) vs POWERGECK (GEL)."""
        _b_tab_id, _b_gel_id, today_str = self._seed_two_formulation_transactions()

        from database.purchase_report_dao import PurchaseReportDAO
        from database.sales_report_dao import SalesReportDAO
        from database.expiry_report_dao import ExpiryReportDAO
        from database.stock_reports_dao import StockReportsDAO
        from database.sales_reports_dao import SalesReportsDAO
        from database.purchase_reports_dao import PurchaseReportsDAO
        from screens.purchase_report import PurchaseReportPage
        from screens.sales_report import SalesReportPage

        # DAO filter options include unit_name
        pur_opts = PurchaseReportDAO.get_filter_options()["items"]
        sal_opts = SalesReportDAO.get_filter_options()["items"]
        exp_opts = ExpiryReportDAO.get_filter_options()["items"]
        for opts in (pur_opts, sal_opts, exp_opts):
            pg_units = {r["id"]: r["unit_name"] for r in opts if r["item_name"] == "POWERGECK"}
            self.assertEqual(pg_units, {self.item_tab_id: "TABLET", self.item_gel_id: "GEL"})

        # PurchaseReport UI filter resolves exact item_id from 'NAME (UNIT)' and rejects ambiguous bare name
        pr = PurchaseReportPage()
        self.assertIsNone(pr.item_edit.exact_id_for_text("POWERGECK"))
        self.assertEqual(pr.item_edit.exact_id_for_text("POWERGECK (TABLET)"), self.item_tab_id)
        self.assertEqual(pr.item_edit.exact_id_for_text("POWERGECK (GEL)"), self.item_gel_id)
        tab_pur_rows = PurchaseReportDAO.get_purchase_report(item_id=self.item_tab_id)["rows"]
        gel_pur_rows = PurchaseReportDAO.get_purchase_report(item_id=self.item_gel_id)["rows"]
        self.assertEqual(len(tab_pur_rows), 1)
        self.assertEqual(len(gel_pur_rows), 1)
        self.assertEqual(tab_pur_rows[0]["batch_no"], "PGT-01")
        self.assertEqual(gel_pur_rows[0]["batch_no"], "PGG-01")
        pr.close()

        # SalesReport UI filter
        sr = SalesReportPage()
        self.assertIsNone(sr.item_edit.exact_id_for_text("POWERGECK"))
        self.assertEqual(sr.item_edit.exact_id_for_text("POWERGECK (TABLET)"), self.item_tab_id)
        self.assertEqual(sr.item_edit.exact_id_for_text("POWERGECK (GEL)"), self.item_gel_id)
        tab_sal_rows = SalesReportDAO.get_sales_report(item_id=self.item_tab_id)["rows"]
        gel_sal_rows = SalesReportDAO.get_sales_report(item_id=self.item_gel_id)["rows"]
        self.assertEqual(sum(float(r["sale_qty"]) for r in tab_sal_rows), 4.0)
        self.assertEqual(sum(float(r["sale_qty"]) for r in gel_sal_rows), 3.0)
        sr.close()

        # Stock Item List & Itemwise Reports keep both rows separate
        item_list = StockReportsDAO.get_item_list()
        pg_stock_rows = {r["id"]: r for r in item_list if r["item_name"] == "POWERGECK"}
        self.assertEqual(len(pg_stock_rows), 2)
        self.assertEqual(pg_stock_rows[self.item_tab_id]["unit_name"], "TABLET")
        self.assertEqual(float(pg_stock_rows[self.item_tab_id]["bal_qty"]), 41.0)
        self.assertEqual(pg_stock_rows[self.item_gel_id]["unit_name"], "GEL")
        self.assertEqual(float(pg_stock_rows[self.item_gel_id]["bal_qty"]), 25.0)

        daily = SalesReportsDAO.get_daily_itemwise_sales(today_str)["rows"]
        pg_daily = {r["unit_name"]: float(r["quantity"]) for r in daily if r["item_name"] == "POWERGECK"}
        self.assertEqual(pg_daily, {"TABLET": 4.0, "GEL": 3.0})

        pur_iw = PurchaseReportsDAO.get_itemwise_purchase(from_date=today_str, to_date=today_str, item_id=self.item_gel_id)
        self.assertEqual(len(pur_iw), 1)
        self.assertEqual(float(pur_iw[0]["pay_qty"]), 20.0)

    def test_05_batch_2157_sql_export_imports_cleanly_with_fk_enforcement(self):
        """Verify database_exports/batch_2157_export.sql imports cleanly into an isolated schema DB."""
        sql_path = os.path.join(_REPO_ROOT, "database_exports", "batch_2157_export.sql")
        self.assertTrue(os.path.exists(sql_path), f"Missing export file: {sql_path}")

        export_db = os.path.join(self._tmpdir, "verify_2157_import.db")
        if os.path.exists(export_db):
            os.remove(export_db)

        # Clone empty schema structure from isolated test DB
        src = sqlite3.connect(self._test_db)
        ddls = [
            r[0]
            for r in src.execute(
                "SELECT sql FROM sqlite_master WHERE type IN ('table', 'index') AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, rootpage"
            ).fetchall()
        ]
        src.close()

        dst = sqlite3.connect(export_db)
        dst.execute("PRAGMA foreign_keys = OFF;")
        for ddl in ddls:
            dst.execute(ddl)
        dst.commit()

        with open(sql_path, "r", encoding="utf-8") as f:
            dst.executescript(f.read())

        self.assertEqual(dst.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(dst.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        sb_rows = dst.execute("SELECT id, item_id, batch_no FROM stock_batches").fetchall()
        self.assertEqual(sb_rows, [(4571, 1301, "ST-2157")])
        self.assertEqual(dst.execute("SELECT COUNT(*) FROM purchase_invoice_items").fetchone()[0], 5)
        self.assertEqual(dst.execute("SELECT COUNT(*) FROM sales_invoice_items").fetchone()[0], 99)
        self.assertEqual(dst.execute("SELECT COUNT(*) FROM app_users").fetchone()[0], 0)
        self.assertEqual(dst.execute("SELECT COUNT(*) FROM auth_audit_log").fetchone()[0], 0)
        dst.close()


if __name__ == "__main__":
    unittest.main()
