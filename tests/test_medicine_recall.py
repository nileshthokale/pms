"""Comprehensive tests for Part-2 Item 4: Medicine Recall Report & Batch Recall Sale Block.

All tests run strictly against isolated temporary databases via PHARMACY_DB.
Never touches production data/pharmacy.db.
"""

from __future__ import annotations

import csv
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

import openpyxl
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from database import auth
from database.account_roles import ensure_system_ledgers
from database.audit_log_dao import AuditLogDAO
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.doctor_dao import DoctorDAO
from database.financial_year import ensure_default_financial_year
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.recall_report_dao import (
    RecallReportDAO,
    format_stock_display,
    get_batch_recall_report,
    mark_batch_recalled,
    unmark_batch_recalled,
)
from database.sales_dao import RecalledBatchError, SalesDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO
from ui import theme


class MedicineRecallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="pms_recall_")
        cls.db_path = os.path.join(cls._tmpdir.name, "test_recall.db")
        cls._orig_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = cls.db_path
        init_database()
        auth.ensure_auth_schema()
        ensure_default_financial_year()
        ensure_system_ledgers()
        cls.app = QApplication.instance() or QApplication([])
        cls.admin_user = auth.create_first_admin("owner_recall", "AdminPass123!")
        cls.staff_reports = auth.create_user(
            cls.admin_user, "staff_reports", "StaffPass123!", auth.ROLE_PHARMACIST_STAFF
        )
        auth.set_user_permissions(
            cls.admin_user,
            cls.staff_reports["id"],
            {"sale_entry": True, "reports": True},
        )
        cls.staff_reports = auth.authenticate("staff_reports", "StaffPass123!")
        cls.staff_noreports = auth.create_user(
            cls.admin_user, "staff_saleonly", "StaffPass123!", auth.ROLE_PHARMACIST_STAFF
        )
        auth.set_user_permissions(
            cls.admin_user,
            cls.staff_noreports["id"],
            {"sale_entry": True},
        )
        cls.staff_noreports = auth.authenticate("staff_saleonly", "StaffPass123!")

    @classmethod
    def tearDownClass(cls):
        auth.session.logout()
        if cls._orig_db is not None:
            os.environ["PHARMACY_DB"] = cls._orig_db
        else:
            os.environ.pop("PHARMACY_DB", None)
        cls._tmpdir.cleanup()

    def setUp(self):
        auth.session.logout()
        self._msgs: list[tuple[str, str]] = []
        self._msg_patch = mock.patch.multiple(
            QMessageBox,
            warning=lambda _p, t, m: (self._msgs.append((t, m)), QMessageBox.Ok)[1],
            information=lambda _p, t, m: (self._msgs.append((t, m)), QMessageBox.Ok)[1],
            critical=lambda _p, t, m: (self._msgs.append((t, m)), QMessageBox.Ok)[1],
        )
        self._msg_patch.start()
        self.addCleanup(self._msg_patch.stop)

        conn = get_connection()
        try:
            for tbl in (
                "ledger_transactions",
                "credit_note_settlements",
                "debit_note_settlements",
                "credit_note_items",
                "credit_notes",
                "debit_note_items",
                "debit_notes",
                "sales_invoice_items",
                "sales_invoices",
                "purchase_invoice_items",
                "purchase_invoices",
                "stock_adjustments",
                "stock_batches",
                "patient_addresses",
                "items",
                "companies",
                "units",
                "suppliers",
                "customers",
                "doctors",
            ):
                conn.execute(f"DELETE FROM {tbl}")
            conn.commit()
        finally:
            conn.close()

        self.future_exp = (date.today() + timedelta(days=365)).strftime("%Y-%m-%d")
        self.today = date.today().isoformat()
        self.comp_id = CompanyDAO.insert("MICRO LABS LTD", "MICRO")
        self.unit_id = UnitDAO.insert("TABLET")
        self.sup_id = SupplierDAO.insert(
            "SHREE PHARMA DIST", contact_no="9822001122", state="MAHARASHTRA"
        )
        self.cust_id = CustomerDAO.insert(
            "RAMESH PATIL", contact_no="9876543210", address="RAHURI", state="MAHARASHTRA"
        )
        self.doc_id = DoctorDAO.insert("DR. KULKARNI")
        self.item_id = ItemDAO.insert(
            item_name="DOLO 650 TAB",
            unit_id=self.unit_id,
            company_id=self.comp_id,
            pack_size="10",
            tax_structure="GST 12%",
            mrp=30.0,
            rate=20.0,
        )
        # Purchase batch A (recalled candidate) + batch B (healthy batch)
        PurchaseDAO.insert_invoice(
            voucher_no="PUR-REC-001",
            voucher_date=self.today,
            voucher_time="09:30",
            purchase_type="Credit",
            supplier_id=self.sup_id,
            invoice_no="INV-MIC-7788",
            invoice_date=self.today,
            invoice_net_amount=220.0,
            bill_discount=0.0,
            due_date=self.today,
            total_amount=200.0,
            gst_amount=24.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=224.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_id,
                    "pack_size": "10",
                    "pay_qty": 10.0,
                    "free_qty": 2.0,
                    "batch_no": "REC-B1",
                    "expiry": self.future_exp,
                    "rate": 20.0,
                    "mrp": 30.0,
                    "discount": 0.0,
                    "gst_percent": 12.0,
                    "gst_amount": 24.0,
                    "amount": 224.0,
                    "purchase_rate": 20.0,
                    "net_rate": 18.67,
                    "pp": 18.67,
                },
                {
                    "item_id": self.item_id,
                    "pack_size": "10",
                    "pay_qty": 5.0,
                    "free_qty": 0.0,
                    "batch_no": "OK-B2",
                    "expiry": self.future_exp,
                    "rate": 20.0,
                    "mrp": 30.0,
                    "discount": 0.0,
                    "gst_percent": 12.0,
                    "gst_amount": 12.0,
                    "amount": 112.0,
                    "purchase_rate": 20.0,
                    "net_rate": 22.40,
                    "pp": 22.40,
                },
            ],
        )
        batches = {b["batch_no"]: b for b in StockDAO.get_stock_batches_for_item(self.item_id)}
        self.batch_rec = batches["REC-B1"]
        self.batch_ok = batches["OK-B2"]

        # Bill 1: named customer with contact_no on customers table
        self.bill1_id = SalesDAO.insert_invoice(
            bill_no="BILL-R-001",
            sale_date=self.today,
            sale_time="10:15",
            sale_type="Cash",
            customer_id=self.cust_id,
            patient_name="RAMESH PATIL",
            doctor_id=self.doc_id,
            discount=0.0,
            paid_amount=45.0,
            total_amount=45.0,
            round_off=0.0,
            net_amount=45.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_rec["id"],
                    "pack_size": "10",
                    "location": "A1",
                    "batch_no": "REC-B1",
                    "expiry": self.future_exp,
                    "mrp": 30.0,
                    "sale_qty": 15.0,
                    "discount_amount": 0.0,
                    "amount": 45.0,
                }
            ],
        )
        # Bill 2: walk-in patient whose mobile was saved in patient_addresses
        walkin_id = CustomerDAO.get_or_create_walkin()
        CustomerDAO.save_patient_address(
            patient_name="SUNITA DESHMUKH",
            address="SHIRDI",
            customer_id=walkin_id,
            contact_no="9123456789",
        )
        self.bill2_id = SalesDAO.insert_invoice(
            bill_no="BILL-R-002",
            sale_date=self.today,
            sale_time="12:40",
            sale_type="Cash",
            customer_id=walkin_id,
            patient_name="SUNITA DESHMUKH",
            doctor_id=self.doc_id,
            discount=0.0,
            paid_amount=30.0,
            total_amount=30.0,
            round_off=0.0,
            net_amount=30.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_rec["id"],
                    "pack_size": "10",
                    "location": "A1",
                    "batch_no": "REC-B1",
                    "expiry": self.future_exp,
                    "mrp": 30.0,
                    "sale_qty": 10.0,
                    "discount_amount": 0.0,
                    "amount": 30.0,
                }
            ],
        )

    def test_schema_columns_default_not_recalled(self):
        conn = get_connection()
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(stock_batches)").fetchall()}
            for col in ("is_recalled", "recalled_at", "recalled_reason", "recalled_by"):
                self.assertIn(col, cols)
            row = conn.execute(
                "SELECT is_recalled, recalled_at, recalled_reason, recalled_by FROM stock_batches WHERE id = ?",
                (self.batch_rec["id"],),
            ).fetchone()
            self.assertEqual(row["is_recalled"], 0)
            self.assertEqual(row["recalled_at"], "")
            self.assertEqual(row["recalled_reason"], "")
            self.assertEqual(row["recalled_by"], "")
        finally:
            conn.close()

    def test_format_stock_display_loose_and_pack(self):
        d = format_stock_display(95, "10", "TABLET")
        self.assertEqual(d["full_packs"], 9)
        self.assertEqual(d["remainder_loose"], 5.0)
        self.assertIn("95 loose", d["display"])
        self.assertIn("9 Packs + 5 Loose", d["display"])

    def test_get_batch_recall_report_accuracy(self):
        # Purchased 10 pay + 2 free = 12 packs * 10 = 120 loose. Sold 15 + 10 = 25. Remaining = 95.
        report_by_no = get_batch_recall_report(self.item_id, "REC-B1")
        report_by_id = get_batch_recall_report(self.item_id, self.batch_rec["id"])
        self.assertEqual(report_by_no["batch"]["id"], report_by_id["batch"]["id"])

        batch = report_by_no["batch"]
        self.assertEqual(batch["stock_qty"], 95.0)
        self.assertIn("9 Packs + 5 Loose", batch["stock_display"])
        self.assertFalse(batch["is_recalled"])

        p_sources = report_by_no["purchase_sources"]
        self.assertEqual(len(p_sources), 1)
        self.assertEqual(p_sources[0]["supplier_name"], "SHREE PHARMA DIST")
        self.assertEqual(p_sources[0]["invoice_no"], "INV-MIC-7788")
        self.assertEqual(p_sources[0]["voucher_no"], "PUR-REC-001")
        self.assertEqual(p_sources[0]["pay_qty"], 10.0)
        self.assertEqual(p_sources[0]["free_qty"], 2.0)
        self.assertEqual(p_sources[0]["total_loose_qty"], 120.0)

        sales = report_by_no["sales_bills"]
        self.assertEqual(len(sales), 2)
        by_bill = {s["bill_no"]: s for s in sales}
        self.assertEqual(by_bill["BILL-R-001"]["patient_name"], "RAMESH PATIL")
        self.assertEqual(by_bill["BILL-R-001"]["phone"], "9876543210")
        self.assertEqual(by_bill["BILL-R-001"]["sale_qty"], 15.0)
        self.assertEqual(by_bill["BILL-R-001"]["sale_date"], self.today)
        self.assertEqual(by_bill["BILL-R-001"]["net_amount"], 45.0)

        self.assertEqual(by_bill["BILL-R-002"]["patient_name"], "SUNITA DESHMUKH")
        self.assertEqual(by_bill["BILL-R-002"]["phone"], "9123456789")
        self.assertEqual(by_bill["BILL-R-002"]["sale_qty"], 10.0)
        self.assertEqual(by_bill["BILL-R-002"]["net_amount"], 30.0)

        self.assertEqual(report_by_no["summary"]["total_sold_qty"], 25.0)
        self.assertEqual(report_by_no["summary"]["bill_count"], 2)
        self.assertEqual(report_by_no["summary"]["unique_patient_count"], 2)

    def test_mark_recalled_blocks_sale_and_logs_audit_while_other_batch_sells(self):
        # Blank reason rejected
        with self.assertRaises(ValueError):
            mark_batch_recalled(self.batch_rec["id"], "   ", actor=self.admin_user)

        # Unauthorized staff (no reports/stock_adj) cannot mark
        with self.assertRaises(auth.PermissionDenied):
            mark_batch_recalled(self.batch_rec["id"], "Defect", actor=self.staff_noreports)

        # Authorized staff can mark recall
        updated = mark_batch_recalled(
            self.batch_rec["id"],
            "FDA Class II recall circular #44",
            actor=self.staff_reports,
        )
        self.assertTrue(updated["is_recalled"])
        self.assertEqual(updated["recalled_by"], "staff_reports")
        self.assertIn("FDA Class II", updated["recalled_reason"])

        # Audit log recorded (filter by this batch's id because bill_audit_log is immutable)
        logs = [
            r for r in AuditLogDAO.get_audit_logs(
                module="STOCK_BATCH", action="RECALL", actor=self.admin_user
            )
            if r["doc_id"] == self.batch_rec["id"]
        ]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["doc_id"], self.batch_rec["id"])
        self.assertEqual(logs[0]["doc_no"], "REC-B1")
        self.assertEqual(logs[0]["user_name"], "staff_reports")
        self.assertIn("DOLO 650 TAB", logs[0]["reason"])
        self.assertIn("FDA Class II", logs[0]["reason"])

        # Recalled batch remains visible in StockDAO and RecallReportDAO
        stock_batches = {b["id"]: b for b in StockDAO.get_by_item(self.item_id)}
        self.assertIn(self.batch_rec["id"], stock_batches)
        self.assertEqual(stock_batches[self.batch_rec["id"]]["is_recalled"], 1)

        # New sale from recalled batch is BLOCKED with clear RecalledBatchError
        with self.assertRaises(RecalledBatchError) as ctx:
            SalesDAO.insert_invoice(
                bill_no="BILL-BLK-001",
                sale_date=self.today,
                sale_time="14:00",
                sale_type="Cash",
                customer_id=self.cust_id,
                patient_name="RAMESH PATIL",
                doctor_id=self.doc_id,
                discount=0.0,
                paid_amount=30.0,
                total_amount=30.0,
                round_off=0.0,
                net_amount=30.0,
                remarks="",
                items=[
                    {
                        "item_id": self.item_id,
                        "stock_batch_id": self.batch_rec["id"],
                        "pack_size": "10",
                        "location": "A1",
                        "batch_no": "REC-B1",
                        "expiry": self.future_exp,
                        "mrp": 30.0,
                        "sale_qty": 10.0,
                        "discount_amount": 0.0,
                        "amount": 30.0,
                    }
                ],
            )
        msg = str(ctx.exception)
        self.assertIn("REC-B1", msg)
        self.assertIn("DOLO 650 TAB", msg)
        self.assertIn("FDA Class II recall circular #44", msg)

        # Stock untouched after blocked sale
        self.assertEqual(StockDAO.get_stock_batch_by_id(self.batch_rec["id"])["stock_qty"], 95.0)

        # Updating an existing invoice to use recalled batch is also BLOCKED
        with self.assertRaises(RecalledBatchError):
            SalesDAO.update_invoice(
                invoice_id=self.bill1_id,
                bill_no="BILL-R-001",
                sale_date=self.today,
                sale_time="10:15",
                sale_type="Cash",
                customer_id=self.cust_id,
                patient_name="RAMESH PATIL",
                doctor_id=self.doc_id,
                discount=0.0,
                paid_amount=30.0,
                total_amount=30.0,
                round_off=0.0,
                net_amount=30.0,
                remarks="",
                items=[
                    {
                        "item_id": self.item_id,
                        "stock_batch_id": self.batch_rec["id"],
                        "pack_size": "10",
                        "location": "A1",
                        "batch_no": "REC-B1",
                        "expiry": self.future_exp,
                        "mrp": 30.0,
                        "sale_qty": 10.0,
                        "discount_amount": 0.0,
                        "amount": 30.0,
                    }
                ],
            )

        # Non-recalled batch OK-B2 of the SAME item still sells normally!
        ok_bill_id = SalesDAO.insert_invoice(
            bill_no="BILL-OK-001",
            sale_date=self.today,
            sale_time="14:05",
            sale_type="Cash",
            customer_id=self.cust_id,
            patient_name="RAMESH PATIL",
            doctor_id=self.doc_id,
            discount=0.0,
            paid_amount=15.0,
            total_amount=15.0,
            round_off=0.0,
            net_amount=15.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_ok["id"],
                    "pack_size": "10",
                    "location": "A1",
                    "batch_no": "OK-B2",
                    "expiry": self.future_exp,
                    "mrp": 30.0,
                    "sale_qty": 5.0,
                    "discount_amount": 0.0,
                    "amount": 15.0,
                }
            ],
        )
        self.assertGreater(ok_bill_id, 0)
        self.assertEqual(StockDAO.get_stock_batch_by_id(self.batch_ok["id"])["stock_qty"], 45.0)

    def test_unmark_recalled_admin_only_reenables_sale_and_logs(self):
        mark_batch_recalled(self.batch_rec["id"], "Suspicious seal", actor=self.admin_user)

        # Non-admin staff CANNOT clear recall
        with self.assertRaises(auth.PermissionDenied):
            unmark_batch_recalled(
                self.batch_rec["id"], "Trying to clear", actor=self.staff_reports
            )
        # Blank reason rejected even for admin
        with self.assertRaises(ValueError):
            unmark_batch_recalled(self.batch_rec["id"], "", actor=self.admin_user)

        # Admin clears recall
        cleared = unmark_batch_recalled(
            self.batch_rec["id"], "Distributor lab clearance received", actor=self.admin_user
        )
        self.assertFalse(cleared["is_recalled"])
        self.assertEqual(cleared["recalled_reason"], "")

        logs = AuditLogDAO.get_audit_logs(
            module="STOCK_BATCH", action="UNRECALL", actor=self.admin_user
        )
        self.assertEqual(len(logs), 1)
        self.assertIn("lab clearance", logs[0]["reason"])

        # Sale succeeds again
        new_id = SalesDAO.insert_invoice(
            bill_no="BILL-UNREC-001",
            sale_date=self.today,
            sale_time="15:00",
            sale_type="Cash",
            customer_id=self.cust_id,
            patient_name="RAMESH PATIL",
            doctor_id=self.doc_id,
            discount=0.0,
            paid_amount=15.0,
            total_amount=15.0,
            round_off=0.0,
            net_amount=15.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_rec["id"],
                    "pack_size": "10",
                    "location": "A1",
                    "batch_no": "REC-B1",
                    "expiry": self.future_exp,
                    "mrp": 30.0,
                    "sale_qty": 5.0,
                    "discount_amount": 0.0,
                    "amount": 15.0,
                }
            ],
        )
        self.assertGreater(new_id, 0)
        self.assertEqual(StockDAO.get_stock_batch_by_id(self.batch_rec["id"])["stock_qty"], 90.0)

    def test_excel_and_csv_exports(self):
        mark_batch_recalled(self.batch_rec["id"], "Batch label mismatch", actor=self.admin_user)
        report = get_batch_recall_report(self.item_id, "REC-B1")

        csv_path = os.path.join(self._tmpdir.name, "recall.csv")
        xlsx_path = os.path.join(self._tmpdir.name, "recall.xlsx")
        RecallReportDAO.export_to_csv(report, csv_path)
        RecallReportDAO.export_to_excel(report, xlsx_path)

        with open(csv_path, encoding="utf-8-sig") as fh:
            rows = list(csv.reader(fh))
        flat = "\n".join(",".join(r) for r in rows)
        for token in (
            "DOLO 650 TAB",
            "REC-B1",
            "RECALLED",
            "Batch label mismatch",
            "9 Packs + 5 Loose",
            "SHREE PHARMA DIST",
            "INV-MIC-7788",
            "BILL-R-001",
            "RAMESH PATIL",
            "9876543210",
            "BILL-R-002",
            "SUNITA DESHMUKH",
            "9123456789",
        ):
            self.assertIn(token, flat, f"Missing {token!r} in CSV export")

        wb = openpyxl.load_workbook(xlsx_path)
        self.assertIn("Recall Report", wb.sheetnames)
        self.assertIn("Purchase Sources", wb.sheetnames)
        self.assertIn("Sold Bills", wb.sheetnames)

        ws = wb["Recall Report"]
        sheet_text = "\n".join(
            str(cell.value)
            for row in ws.iter_rows()
            for cell in row
            if cell.value is not None
        )
        for token in (
            "DOLO 650 TAB",
            "REC-B1",
            "RECALLED",
            "Batch label mismatch",
            "SHREE PHARMA DIST",
            "INV-MIC-7788",
            "RAMESH PATIL",
            "9876543210",
            "SUNITA DESHMUKH",
            "9123456789",
        ):
            self.assertIn(token, sheet_text, f"Missing {token!r} in Excel export")
        self.assertEqual(wb["Purchase Sources"].max_row, 2)
        self.assertEqual(wb["Sold Bills"].max_row, 3)

    def test_counter_sale_shows_recalled_and_blocks_add(self):
        mark_batch_recalled(self.batch_rec["id"], "Quality hold", actor=self.admin_user)
        from screens.counter_sale import CounterSalePage

        page = CounterSalePage()
        self.addCleanup(page.close)
        eb = page._sale_panel._entry_bar
        item_idx = eb.item_combo.findData(self.item_id)
        self.assertGreaterEqual(item_idx, 0)
        eb.item_combo.setCurrentIndex(item_idx)
        eb._on_item_changed(item_idx, focus_batch=False)

        labels = [eb.batch_combo.itemText(i) for i in range(eb.batch_combo.count())]
        rec_labels = [l for l in labels if "REC-B1" in l]
        ok_labels = [l for l in labels if "OK-B2" in l]
        self.assertEqual(len(rec_labels), 1)
        self.assertTrue(rec_labels[0].startswith("[RECALLED]"))
        self.assertEqual(len(ok_labels), 1)
        self.assertNotIn("[RECALLED]", ok_labels[0])

        # Verify TableComboBox popup row also displays [RECALLED]
        popup_texts = [
            eb.batch_combo._table_model.item(r, 0).text()
            for r in range(eb.batch_combo._table_model.rowCount())
        ]
        self.assertTrue(any("[RECALLED] REC-B1" in t for t in popup_texts))
        self.assertTrue(any(t == "OK-B2" for t in popup_texts))

        # Selecting recalled batch and attempting to add is blocked with warning
        rec_idx = eb.batch_combo.findData(self.batch_rec["id"])
        eb.batch_combo.setCurrentIndex(rec_idx)
        eb.qty_edit.setText("2")
        self._msgs.clear()
        page._sale_panel._on_add_item()
        self.assertEqual(len(page._sale_panel._item_rows), 0)
        self.assertTrue(any("RECALLED" in m.upper() for _t, m in self._msgs))

    def test_ui_permissions_theme_and_screenshot(self):
        from screens.recall_report import RecallReportPage
        from ui.main_window import PharmacyMainWindow

        mark_batch_recalled(
            self.batch_rec["id"],
            "Manufacturer recall circular #44 - defective blister seal",
            actor=self.admin_user,
        )

        # Staff WITHOUT reports permission cannot access menu route
        auth.session.user = self.staff_noreports
        self.assertFalse(auth.session.can_access_menu("Reports", "Medicine Recall Report"))

        # Staff WITH reports permission can open menu, mark visible, clear hidden
        auth.session.user = self.staff_reports
        self.assertTrue(auth.session.can_access_menu("Reports", "Medicine Recall Report"))
        page_staff = RecallReportPage()
        self.addCleanup(page_staff.close)
        page_staff.select_item_and_batch(self.item_id, self.batch_rec["id"])
        self.assertTrue(page_staff.clear_recall_btn.isHidden())
        self.assertFalse(page_staff.mark_recall_btn.isHidden())

        # Admin sees Clear Recall button and can route via MainWindow
        auth.session.user = self.admin_user
        win = PharmacyMainWindow(initialize_database=False)
        self.addCleanup(win.close)
        win._on_menu_action("Reports", "Medicine Recall Report")
        page = win._stack.currentWidget()
        self.assertIsInstance(page, RecallReportPage)
        self.assertFalse(page.clear_recall_btn.isHidden())
        page.select_item_and_batch(self.item_id, self.batch_rec["id"])
        self.assertEqual(page.purchase_table.rowCount(), 1)
        self.assertEqual(page.sales_table.rowCount(), 2)
        self.assertEqual(page._status_badge.text(), "RECALLED")

        # Day & Night theme switching works cleanly (don't dirty data/theme.json)
        orig_mode = theme.theme_manager.mode()
        with mock.patch.object(theme, "_save_mode", lambda *_a, **_kw: None):
            try:
                theme.theme_manager.set_mode("dark")
                page.refresh_theme()
                self.app.processEvents()
                theme.theme_manager.set_mode("light")
                page.refresh_theme()
                self.app.processEvents()
            finally:
                theme.theme_manager.set_mode(orig_mode)
                page.refresh_theme()
                self.app.processEvents()

        # Save screenshot for visual verification when requested
        shot_path = os.environ.get("RECALL_SCREENSHOT_PATH", "").strip()
        if shot_path:
            os.makedirs(os.path.dirname(shot_path), exist_ok=True)
            win.resize(1366, 760)
            win.show()
            self.app.processEvents()
            win.grab().save(shot_path)
            self.assertTrue(os.path.isfile(shot_path))
            self.assertGreater(os.path.getsize(shot_path), 1000)


if __name__ == "__main__":
    unittest.main()
