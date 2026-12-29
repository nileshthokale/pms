"""Comprehensive tests for Item 4: Immutable Bill Edit/Delete Audit Log.

Covers:
1. Immutable ``bill_audit_log`` table and SQLite BEFORE UPDATE / BEFORE DELETE triggers
   raising ``Audit log is immutable``.
2. Edit & Delete audit log creation across Sales, Purchase, Credit Note, and Debit Note
   with user_name, user_role, event_time, module, doc_id, doc_no, action,
   old_amount, new_amount (0.0 on delete), and reason.
3. UI Delete flows on CounterSalePage, PurchaseInvoicePage, CreditNotePage, and
   DebitNotePage enforce mandatory non-empty reason (whitespace-only rejected,
   cancel aborts delete, valid reason deletes and records audit row).
4. Owner/ADMIN-only "Today's Edits & Deletes" report (menu, routing, date/action/module
   filters defaulting to today..today).
5. Strict staff access block: even a staff user with Reports + Delete ticked cannot
   see the menu, open the route, or query AuditLogDAO.get_audit_logs().

All tests run exclusively against isolated temporary databases via PHARMACY_DB.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from database import auth
from database.account_roles import ensure_system_ledgers
from database.audit_log_dao import AuditLogDAO
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import CreditNoteDAO
from database.customer_dao import CustomerDAO
from database.debit_note_dao import DebitNoteDAO
from database.doctor_dao import DoctorDAO
from database.financial_year import ensure_default_financial_year
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO


class BillAuditLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="pms_bill_audit_")
        cls.db_path = os.path.join(cls._tmpdir.name, "test_bill_audit.db")
        cls._orig_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = cls.db_path
        init_database()
        auth.ensure_auth_schema()
        ensure_default_financial_year()
        ensure_system_ledgers()
        cls.app = QApplication.instance() or QApplication([])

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
        self._dialogs: list[tuple[str, str]] = []
        self._msg_patch = mock.patch.multiple(
            QMessageBox,
            warning=self._record_msg,
            information=self._record_msg,
            critical=self._record_msg,
            question=mock.MagicMock(return_value=QMessageBox.Yes),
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
                "stock_batches",
                "item_ingredients",
                "items",
                "doctors",
                "customers",
                "suppliers",
                "units",
                "companies",
                "auth_audit_log",
                "app_user_permissions",
                "app_users",
            ):
                conn.execute(f"DELETE FROM {tbl}")
            # Note: bill_audit_log is immutable (DELETE trigger blocks DELETE!),
            # so each test inspects delta / filters by doc_no or unique IDs.
            conn.commit()
        finally:
            conn.close()

        ensure_system_ledgers()
        self.admin = auth.create_first_admin("owner", "OwnerPass#2026")
        self.staff_reports_delete = auth.create_user(
            self.admin,
            "staff_rd",
            "StaffPass#2026",
            auth.ROLE_PHARMACIST_STAFF,
            permissions=["sale_entry", "purchase_entry", "reports", "delete"],
        )

        self.company_id = CompanyDAO.insert("AuditCo", "AC")
        self.unit_id = UnitDAO.insert("Strip")
        self.supplier_id = SupplierDAO.insert("Audit Supplier")
        self.customer_id = CustomerDAO.insert("Audit Customer")
        self.doctor_id = DoctorDAO.insert("Dr. Audit")
        self.item_id = ItemDAO.insert(
            item_name="AuditTab 500",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="5%",
            mrp=100.0,
            rate=60.0,
        )
        self._seed_stock(voucher_no="PV-SEED-1", batch_no="B-AUD-1", pay_qty=50.0)

    def tearDown(self):
        auth.session.logout()

    def _record_msg(self, parent, title, text, *args, **kwargs):
        self._dialogs.append((str(title), str(text)))
        return QMessageBox.Ok

    def _seed_stock(self, *, voucher_no: str, batch_no: str, pay_qty: float = 20.0) -> int:
        amt = round(pay_qty * 60.0, 2)
        return PurchaseDAO.insert_invoice(
            voucher_no=voucher_no,
            voucher_date=date.today().isoformat(),
            voucher_time="10:00",
            purchase_type="Cash",
            supplier_id=self.supplier_id,
            invoice_no=f"INV-{voucher_no}",
            invoice_date=date.today().isoformat(),
            invoice_net_amount=amt,
            bill_discount=0.0,
            due_date="",
            total_amount=amt,
            gst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=amt,
            round_off=0.0,
            net_amount=amt,
            remarks="",
            items=[
                {
                    "item_id": self.item_id,
                    "pack_size": "10",
                    "pay_qty": pay_qty,
                    "free_qty": 0.0,
                    "batch_no": batch_no,
                    "expiry": "12/29",
                    "rate": 60.0,
                    "mrp": 100.0,
                    "discount": 0.0,
                    "gst_percent": 0.0,
                    "gst_amount": 0.0,
                    "amount": amt,
                    "purchase_rate": 60.0,
                    "net_rate": 60.0,
                    "pp": 60.0,
                }
            ],
        )

    def _first_batch(self, batch_no: str = "B-AUD-1") -> dict:
        for b in StockDAO.get_stock_batches_for_item(self.item_id):
            if b["batch_no"] == batch_no:
                return b
        raise AssertionError(f"Batch {batch_no} not found")

    def _create_sale(self, *, bill_no: str = "2026-2027-901", qty: float = 5.0) -> int:
        batch = self._first_batch()
        amt = round(qty * 10.0, 2)
        return SalesDAO.insert_invoice(
            bill_no=bill_no,
            sale_date=date.today().isoformat(),
            sale_time="11:00",
            sale_type="Cash",
            customer_id=self.customer_id,
            patient_name="AUDIT PATIENT",
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=amt,
            total_amount=amt,
            round_off=0.0,
            net_amount=amt,
            remarks="",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": batch["id"],
                    "pack_size": "10",
                    "location": "",
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "mrp": 100.0,
                    "sale_qty": qty,
                    "discount_amount": 0.0,
                    "amount": amt,
                }
            ],
        )

    # ── 1. Immutability proofs ────────────────────────────────────────

    def test_01_sql_update_and_delete_raise_immutability_error(self):
        auth.session.login("owner", "OwnerPass#2026")
        row_id = AuditLogDAO.record(
            module="SALES",
            doc_id=101,
            doc_no="2026-2027-IMM-1",
            action="EDIT",
            old_amount=150.0,
            new_amount=180.0,
            reason="Qty adjusted",
        )
        self.assertGreater(row_id, 0)

        conn = get_connection()
        try:
            with self.assertRaisesRegex(sqlite3.DatabaseError, "Audit log is immutable"):
                conn.execute(
                    "UPDATE bill_audit_log SET reason = 'Tampered' WHERE id = ?",
                    (row_id,),
                )
            with self.assertRaisesRegex(sqlite3.DatabaseError, "Audit log is immutable"):
                conn.execute("DELETE FROM bill_audit_log WHERE id = ?", (row_id,))

            stored = conn.execute(
                "SELECT * FROM bill_audit_log WHERE id = ?", (row_id,)
            ).fetchone()
            self.assertIsNotNone(stored)
            self.assertEqual(stored["reason"], "Qty adjusted")
        finally:
            conn.close()

    # ── 2. Sales Edit & Delete audit logs ─────────────────────────────

    def test_02_sales_edit_and_delete_logged_with_amounts_user_and_reason(self):
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        inv_id = self._create_sale(bill_no="2026-2027-S01", qty=5.0)
        batch = self._first_batch()

        SalesDAO.update_invoice(
            invoice_id=inv_id,
            bill_no="2026-2027-S01",
            sale_date=date.today().isoformat(),
            sale_time="11:15",
            sale_type="Cash",
            customer_id=self.customer_id,
            patient_name="AUDIT PATIENT",
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=80.0,
            total_amount=80.0,
            round_off=0.0,
            net_amount=80.0,
            remarks="edited",
            reason="Customer added 3 more tablets",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": batch["id"],
                    "pack_size": "10",
                    "location": "",
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "mrp": 100.0,
                    "sale_qty": 8.0,
                    "discount_amount": 0.0,
                    "amount": 80.0,
                }
            ],
        )

        edit_logs = [
            r for r in AuditLogDAO.get_audit_logs(module="SALES", action="EDIT")
            if r["doc_id"] == inv_id and r["doc_no"] == "2026-2027-S01"
        ]
        self.assertEqual(len(edit_logs), 1)
        e = edit_logs[0]
        self.assertEqual(e["user_name"], "owner")
        self.assertEqual(e["user_role"], auth.ROLE_ADMIN)
        self.assertEqual(e["old_amount"], 50.0)
        self.assertEqual(e["new_amount"], 80.0)
        self.assertEqual(e["reason"], "Customer added 3 more tablets")
        self.assertRegex(e["event_time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

        SalesDAO.delete_invoice(inv_id, reason="Duplicate counter entry")
        del_logs = [
            r for r in AuditLogDAO.get_audit_logs(module="SALES", action="DELETE")
            if r["doc_id"] == inv_id and r["doc_no"] == "2026-2027-S01"
        ]
        self.assertEqual(len(del_logs), 1)
        d = del_logs[0]
        self.assertEqual(d["user_name"], "owner")
        self.assertEqual(d["user_role"], auth.ROLE_ADMIN)
        self.assertEqual(d["old_amount"], 80.0)
        self.assertEqual(d["new_amount"], 0.0)
        self.assertEqual(d["reason"], "Duplicate counter entry")

    # ── 3. Purchase Edit & Delete audit logs ──────────────────────────

    def test_03_purchase_edit_and_delete_logged(self):
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        pid = self._seed_stock(voucher_no="PV-AUD-100", batch_no="B-PUR-1", pay_qty=10.0)

        PurchaseDAO.update_invoice(
            invoice_id=pid,
            voucher_no="PV-AUD-100",
            voucher_date=date.today().isoformat(),
            voucher_time="12:00",
            purchase_type="Cash",
            supplier_id=self.supplier_id,
            invoice_no="INV-PV-AUD-100",
            invoice_date=date.today().isoformat(),
            invoice_net_amount=900.0,
            bill_discount=0.0,
            due_date="",
            total_amount=900.0,
            gst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=900.0,
            round_off=0.0,
            net_amount=900.0,
            remarks="revised",
            reason="Supplier rate corrected",
            items=[
                {
                    "item_id": self.item_id,
                    "pack_size": "10",
                    "pay_qty": 15.0,
                    "free_qty": 0.0,
                    "batch_no": "B-PUR-1",
                    "expiry": "12/29",
                    "rate": 60.0,
                    "mrp": 100.0,
                    "discount": 0.0,
                    "gst_percent": 0.0,
                    "gst_amount": 0.0,
                    "amount": 900.0,
                    "purchase_rate": 60.0,
                    "net_rate": 60.0,
                    "pp": 60.0,
                }
            ],
        )

        edit_logs = [
            r for r in AuditLogDAO.get_audit_logs(module="PURCHASE", action="EDIT")
            if r["doc_id"] == pid and r["doc_no"] == "PV-AUD-100"
        ]
        self.assertEqual(len(edit_logs), 1)
        self.assertEqual(edit_logs[0]["old_amount"], 600.0)
        self.assertEqual(edit_logs[0]["new_amount"], 900.0)
        self.assertEqual(edit_logs[0]["reason"], "Supplier rate corrected")

        PurchaseDAO.delete_invoice(pid, actor=self.admin, reason="Wrong supplier bill")
        del_logs = [
            r for r in AuditLogDAO.get_audit_logs(module="PURCHASE", action="DELETE")
            if r["doc_id"] == pid and r["doc_no"] == "PV-AUD-100"
        ]
        self.assertEqual(len(del_logs), 1)
        self.assertEqual(del_logs[0]["old_amount"], 900.0)
        self.assertEqual(del_logs[0]["new_amount"], 0.0)
        self.assertEqual(del_logs[0]["reason"], "Wrong supplier bill")
        self.assertEqual(del_logs[0]["user_name"], "owner")

    # ── 4. Credit Note & Debit Note Edit & Delete audit logs ──────────

    def test_04_credit_note_and_debit_note_edit_delete_logged(self):
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        batch = self._first_batch()

        cn_id = CreditNoteDAO.insert_credit_note(
            {
                "voucher_no": "CN-AUD-1",
                "voucher_date": date.today().isoformat(),
                "voucher_time": "10:15",
                "cn_date": date.today().isoformat(),
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "total_amount": 50.0,
                "ledger_amount": 0.0,
                "add_to_ledger": False,
                "remarks": "",
            },
            [
                {
                    "item_id": self.item_id,
                    "stock_batch_id": batch["id"],
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "pack_size": "10",
                    "rate": 10.0,
                    "mrp": 100.0,
                    "return_qty": 5.0,
                    "less_amount": 0.0,
                    "amount": 50.0,
                    "return_reason": "Sales Return",
                    "price_factor": 1.0,
                }
            ],
        )
        CreditNoteDAO.update_credit_note(
            cn_id,
            {
                "voucher_no": "CN-AUD-1",
                "voucher_date": date.today().isoformat(),
                "voucher_time": "10:20",
                "cn_date": date.today().isoformat(),
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "total_amount": 70.0,
                "ledger_amount": 0.0,
                "add_to_ledger": False,
                "remarks": "",
            },
            [
                {
                    "item_id": self.item_id,
                    "stock_batch_id": batch["id"],
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "pack_size": "10",
                    "rate": 10.0,
                    "mrp": 100.0,
                    "return_qty": 7.0,
                    "less_amount": 0.0,
                    "amount": 70.0,
                    "return_reason": "Sales Return",
                    "price_factor": 1.0,
                }
            ],
            reason="Adjusted returned strips",
        )
        CreditNoteDAO.delete_credit_note(cn_id, reason="Patient kept medicine")

        cn_logs = [
            r for r in AuditLogDAO.get_audit_logs(module="CREDIT_NOTE")
            if r["doc_id"] == cn_id and r["doc_no"] == "CN-AUD-1"
        ]
        self.assertEqual({r["action"] for r in cn_logs}, {"EDIT", "DELETE"})
        cn_edit = next(r for r in cn_logs if r["action"] == "EDIT")
        cn_del = next(r for r in cn_logs if r["action"] == "DELETE")
        self.assertEqual((cn_edit["old_amount"], cn_edit["new_amount"]), (50.0, 70.0))
        self.assertEqual(cn_edit["reason"], "Adjusted returned strips")
        self.assertEqual((cn_del["old_amount"], cn_del["new_amount"]), (70.0, 0.0))
        self.assertEqual(cn_del["reason"], "Patient kept medicine")

        dn_id = DebitNoteDAO.insert_debit_note(
            {
                "voucher_no": "DN-AUD-1",
                "voucher_date": date.today().isoformat(),
                "voucher_time": "10:30",
                "dn_date": date.today().isoformat(),
                "dn_type": "Supplier",
                "supplier_id": self.supplier_id,
                "total_amount": 120.0,
                "ledger_amount": 0.0,
                "add_to_ledger": False,
                "remarks": "",
            },
            [
                {
                    "item_id": self.item_id,
                    "stock_batch_id": batch["id"],
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "pack_size": "10",
                    "rate": 60.0,
                    "mrp": 100.0,
                    "return_qty": 2.0,
                    "free_qty": 0.0,
                    "less_amount": 0.0,
                    "amount": 120.0,
                    "return_reason": "Damaged",
                    "price_factor": 1.0,
                    "is_pack_qty": False,
                }
            ],
        )
        DebitNoteDAO.update_debit_note(
            dn_id,
            {
                "voucher_no": "DN-AUD-1",
                "voucher_date": date.today().isoformat(),
                "voucher_time": "10:35",
                "dn_date": date.today().isoformat(),
                "dn_type": "Supplier",
                "supplier_id": self.supplier_id,
                "total_amount": 180.0,
                "ledger_amount": 0.0,
                "add_to_ledger": False,
                "remarks": "",
            },
            [
                {
                    "item_id": self.item_id,
                    "stock_batch_id": batch["id"],
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "pack_size": "10",
                    "rate": 60.0,
                    "mrp": 100.0,
                    "return_qty": 3.0,
                    "free_qty": 0.0,
                    "less_amount": 0.0,
                    "amount": 180.0,
                    "return_reason": "Damaged",
                    "price_factor": 1.0,
                    "is_pack_qty": False,
                }
            ],
            reason="Found one more damaged strip",
        )
        DebitNoteDAO.delete_debit_note(dn_id, reason="Supplier credit note already settled")

        dn_logs = [
            r for r in AuditLogDAO.get_audit_logs(module="DEBIT_NOTE")
            if r["doc_id"] == dn_id and r["doc_no"] == "DN-AUD-1"
        ]
        self.assertEqual({r["action"] for r in dn_logs}, {"EDIT", "DELETE"})
        dn_edit = next(r for r in dn_logs if r["action"] == "EDIT")
        dn_del = next(r for r in dn_logs if r["action"] == "DELETE")
        self.assertEqual((dn_edit["old_amount"], dn_edit["new_amount"]), (120.0, 180.0))
        self.assertEqual(dn_edit["reason"], "Found one more damaged strip")
        self.assertEqual((dn_del["old_amount"], dn_del["new_amount"]), (180.0, 0.0))
        self.assertEqual(dn_del["reason"], "Supplier credit note already settled")

    # ── 5. UI mandatory reason enforcement ────────────────────────────

    def test_05_delete_reason_dialog_blocks_whitespace_only_reason(self):
        from screens.audit_log_report import DeleteReasonDialog

        dlg = DeleteReasonDialog(summary="Test delete")
        dlg.reason_edit.setText("   \t  ")
        dlg._on_confirm()
        self.assertNotEqual(dlg.result(), QDialog.Accepted)
        self.assertTrue(any(t == "Delete Reason Required" for t, _ in self._dialogs))

        dlg.reason_edit.setText("Damaged batch returned")
        dlg._on_confirm()
        self.assertEqual(dlg.result(), QDialog.Accepted)
        self.assertEqual(dlg.reason(), "Damaged batch returned")

    def test_06_counter_sale_ui_delete_requires_reason_and_logs(self):
        from screens.audit_log_report import DeleteReasonDialog
        from screens.counter_sale import CounterSalePage

        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        inv_id = self._create_sale(bill_no="2026-2027-UIS1", qty=4.0)

        page = CounterSalePage()
        try:
            page._hist_date.setDate(QDate.currentDate())
            page._refresh_history()
            page._hist_table.selectRow(0)

            # Cancel dialog -> bill must NOT be deleted
            with mock.patch.object(DeleteReasonDialog, "exec", return_value=QDialog.Rejected):
                page._on_delete()
            self.assertIsNotNone(SalesDAO.get_by_id(inv_id))

            # Accept dialog with reason -> bill deleted & logged
            with mock.patch.object(DeleteReasonDialog, "exec", return_value=QDialog.Accepted), \
                 mock.patch.object(DeleteReasonDialog, "reason", return_value="Patient cancelled order"):
                page._on_delete()
            self.assertIsNone(SalesDAO.get_by_id(inv_id))

            logs = [
                r for r in AuditLogDAO.get_audit_logs(module="SALES", action="DELETE")
                if r["doc_id"] == inv_id
            ]
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0]["reason"], "Patient cancelled order")
        finally:
            page.close()

    def test_07_purchase_ui_delete_collects_reason_and_logs(self):
        from screens.audit_log_report import DeleteReasonDialog
        from screens.purchase_invoice import PurchaseInvoicePage

        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        pid = self._seed_stock(voucher_no="PV-UIP-1", batch_no="B-UIP-1", pay_qty=5.0)

        page = PurchaseInvoicePage()
        try:
            page._refresh_history()
            row_to_select = None
            for row in range(page._hist_table.rowCount()):
                it = page._hist_table.item(row, 0)
                if it is not None and it.data(Qt.UserRole) == pid:
                    row_to_select = row
                    break
            self.assertIsNotNone(row_to_select)
            page._hist_table.selectRow(row_to_select)

            with mock.patch.object(DeleteReasonDialog, "exec", return_value=QDialog.Accepted), \
                 mock.patch.object(DeleteReasonDialog, "reason", return_value="Entered under wrong supplier"):
                page._on_delete()
            self.assertIsNone(PurchaseDAO.get_by_id(pid))

            logs = [
                r for r in AuditLogDAO.get_audit_logs(module="PURCHASE", action="DELETE")
                if r["doc_id"] == pid
            ]
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0]["reason"], "Entered under wrong supplier")
        finally:
            page.close()

    # ── 6. Owner report & Staff permission blocking ───────────────────

    def test_08_owner_can_open_todays_edits_deletes_report_and_filter(self):
        from screens.audit_log_report import AuditLogReportPage
        from ui.main_window import PharmacyMainWindow

        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))

        today_str = date.today().isoformat()
        yesterday_str = (date.today() - timedelta(days=1)).isoformat()

        AuditLogDAO.record(
            module="SALES",
            doc_id=701,
            doc_no="2026-2027-RPT-1",
            action="EDIT",
            old_amount=100.0,
            new_amount=120.0,
            reason="Today sale edit",
            event_time=f"{today_str} 09:30:00",
        )
        AuditLogDAO.record(
            module="PURCHASE",
            doc_id=702,
            doc_no="PV-RPT-2",
            action="DELETE",
            old_amount=500.0,
            new_amount=0.0,
            reason="Yesterday purchase delete",
            event_time=f"{yesterday_str} 18:10:00",
        )

        win = PharmacyMainWindow(initialize_database=False)
        try:
            QApplication.processEvents()
            reports_actions = {
                a.text(): a for a in win._nav._top_nav_menus["Reports"].actions()
                if not a.isSeparator()
            }
            self.assertIn("Today's Edits & Deletes", reports_actions)
            self.assertTrue(reports_actions["Today's Edits & Deletes"].isVisible())
            self.assertTrue(reports_actions["Today's Edits & Deletes"].isEnabled())

            win._on_menu_action("Reports", "Today's Edits & Deletes")
            page = win._stack.currentWidget()
            self.assertIsInstance(page, AuditLogReportPage)

            # Default filter is today..today -> shows today's edit only, excludes yesterday's
            self.assertEqual(page.from_date.date(), QDate.currentDate())
            self.assertEqual(page.to_date.date(), QDate.currentDate())
            shown_docs = [page._table.item(r, 5).text() for r in range(page._table.rowCount())]
            self.assertIn("2026-2027-RPT-1", shown_docs)
            self.assertNotIn("PV-RPT-2", shown_docs)

            # Expanding date range to yesterday includes PV-RPT-2; action filter narrows it
            page.from_date.setDate(QDate.currentDate().addDays(-1))
            page._on_generate()
            shown_docs = [page._table.item(r, 5).text() for r in range(page._table.rowCount())]
            self.assertIn("2026-2027-RPT-1", shown_docs)
            self.assertIn("PV-RPT-2", shown_docs)

            page.module_combo.setCurrentIndex(page.module_combo.findData("PURCHASE"))
            page.action_combo.setCurrentIndex(page.action_combo.findData("DELETE"))
            shown_docs = [page._table.item(r, 5).text() for r in range(page._table.rowCount())]
            self.assertIn("PV-RPT-2", shown_docs)
            self.assertNotIn("2026-2027-RPT-1", shown_docs)
        finally:
            win.close()

    def test_09_staff_with_reports_and_delete_cannot_see_or_open_or_query_audit_log(self):
        from screens.audit_log_report import AuditLogReportPage
        from ui.main_window import PharmacyMainWindow

        # Even with Reports + Delete ticked, staff has NO security_audit permission
        self.assertTrue(auth.session.login("staff_rd", "StaffPass#2026"))
        self.assertTrue(auth.session.has_permission(auth.PERM_REPORTS))
        self.assertTrue(auth.session.has_permission(auth.PERM_DELETE_TRANSACTIONS))
        self.assertFalse(auth.session.is_admin())
        self.assertFalse(auth.session.can_access_menu("Reports", "Today's Edits & Deletes"))

        # Backend DAO raises PermissionDenied
        with self.assertRaises(auth.PermissionDenied):
            AuditLogDAO.get_audit_logs()
        with self.assertRaises(auth.PermissionDenied):
            AuditLogDAO.get_todays_logs()

        win = PharmacyMainWindow(initialize_database=False)
        try:
            QApplication.processEvents()
            reports_actions = {
                a.text(): a for a in win._nav._top_nav_menus["Reports"].actions()
                if not a.isSeparator()
            }
            self.assertFalse(reports_actions["Today's Edits & Deletes"].isVisible())
            self.assertFalse(reports_actions["Today's Edits & Deletes"].isEnabled())

            # Attempting direct navigation to Today's Edits & Deletes is blocked
            self._dialogs.clear()
            win._on_menu_action("Reports", "Today's Edits & Deletes")
            self.assertNotIsInstance(win._stack.currentWidget(), AuditLogReportPage)
            self.assertTrue(any(t == "Permission denied" for t, _ in self._dialogs))

            # Direct page widget stays empty & refuses query
            self._dialogs.clear()
            direct_page = AuditLogReportPage()
            try:
                self.assertEqual(direct_page._table.rowCount(), 0)
                direct_page._on_generate()
                self.assertEqual(direct_page._table.rowCount(), 0)
                self.assertTrue(any(t == "Permission denied" for t, _ in self._dialogs))
            finally:
                direct_page.close()
        finally:
            win.close()

    def test_10_unauthenticated_menu_route_also_blocked_for_audit_log(self):
        """Without login, MENU_PERMISSIONS still blocks opening Today's Edits & Deletes."""
        self.assertIsNone(auth.session.user)
        self.assertEqual(
            auth.MENU_PERMISSIONS.get("Today's Edits & Deletes"),
            auth.PERM_SECURITY_AUDIT,
        )
        self.assertFalse(auth.session.can_access_menu("Reports", "Today's Edits & Deletes"))

    def test_11_credit_and_debit_note_ui_delete_require_reason_and_log(self):
        from screens.audit_log_report import DeleteReasonDialog
        from screens.credit_note import CreditNotePage
        from screens.debit_note import DebitNotePage

        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        batch = self._first_batch()
        today_str = date.today().isoformat()

        cn_id = CreditNoteDAO.insert_credit_note(
            {
                "voucher_no": "CN-UIC-1",
                "voucher_date": today_str,
                "voucher_time": "10:00",
                "cn_date": today_str,
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "total_amount": 40.0,
                "ledger_amount": 0.0,
                "add_to_ledger": False,
                "remarks": "",
            },
            [
                {
                    "item_id": self.item_id,
                    "stock_batch_id": batch["id"],
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "pack_size": "10",
                    "rate": 10.0,
                    "mrp": 100.0,
                    "return_qty": 4.0,
                    "less_amount": 0.0,
                    "amount": 40.0,
                    "return_reason": "Sales Return",
                    "price_factor": 1.0,
                }
            ],
        )
        cn_page = CreditNotePage()
        try:
            cn_page._refresh_history()
            for r in range(cn_page._hist_table.rowCount()):
                it = cn_page._hist_table.item(r, 0)
                if it is not None and it.data(Qt.UserRole) == cn_id:
                    cn_page._hist_table.selectRow(r)
                    break
            with mock.patch.object(DeleteReasonDialog, "exec", return_value=QDialog.Accepted), \
                 mock.patch.object(DeleteReasonDialog, "reason", return_value="CN entered twice"):
                cn_page._on_delete()
            self.assertIsNone(CreditNoteDAO.get_by_id(cn_id))
            cn_logs = [
                r for r in AuditLogDAO.get_audit_logs(module="CREDIT_NOTE", action="DELETE")
                if r["doc_id"] == cn_id
            ]
            self.assertEqual(len(cn_logs), 1)
            self.assertEqual(cn_logs[0]["reason"], "CN entered twice")
        finally:
            cn_page.close()

        dn_id = DebitNoteDAO.insert_debit_note(
            {
                "voucher_no": "DN-UID-1",
                "voucher_date": today_str,
                "voucher_time": "10:10",
                "dn_date": today_str,
                "dn_type": "Supplier",
                "supplier_id": self.supplier_id,
                "total_amount": 60.0,
                "ledger_amount": 0.0,
                "add_to_ledger": False,
                "remarks": "",
            },
            [
                {
                    "item_id": self.item_id,
                    "stock_batch_id": batch["id"],
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "pack_size": "10",
                    "rate": 60.0,
                    "mrp": 100.0,
                    "return_qty": 1.0,
                    "free_qty": 0.0,
                    "less_amount": 0.0,
                    "amount": 60.0,
                    "return_reason": "Damaged",
                    "price_factor": 1.0,
                    "is_pack_qty": False,
                }
            ],
        )
        dn_page = DebitNotePage()
        try:
            dn_page._refresh_history()
            for r in range(dn_page._hist_table.rowCount()):
                it = dn_page._hist_table.item(r, 0)
                if it is not None and it.data(Qt.UserRole) == dn_id:
                    dn_page._hist_table.selectRow(r)
                    break
            with mock.patch.object(DeleteReasonDialog, "exec", return_value=QDialog.Accepted), \
                 mock.patch.object(DeleteReasonDialog, "reason", return_value="Supplier refused return"):
                dn_page._on_delete()
            self.assertIsNone(DebitNoteDAO.get_by_id(dn_id))
            dn_logs = [
                r for r in AuditLogDAO.get_audit_logs(module="DEBIT_NOTE", action="DELETE")
                if r["doc_id"] == dn_id
            ]
            self.assertEqual(len(dn_logs), 1)
            self.assertEqual(dn_logs[0]["reason"], "Supplier refused return")
        finally:
            dn_page.close()

    def test_12_legacy_unauthenticated_dao_delete_without_reason_still_succeeds_and_logs(self):
        """Legacy programmatic DAO calls without reason or session still succeed cleanly."""
        inv_id = self._create_sale(bill_no="2026-2027-LEG1", qty=2.0)
        self.assertIsNone(auth.session.user)
        SalesDAO.delete_invoice(inv_id)
        self.assertIsNone(SalesDAO.get_by_id(inv_id))

        logs = [
            r for r in AuditLogDAO.get_audit_logs(module="SALES", action="DELETE")
            if r["doc_id"] == inv_id
        ]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["old_amount"], 20.0)
        self.assertEqual(logs[0]["new_amount"], 0.0)
        self.assertEqual(logs[0]["reason"], "")

    def test_13_counter_sale_edit_dialog_logs_edit_in_audit_log(self):
        from screens.counter_sale import CounterSalePage

        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        inv_id = self._create_sale(bill_no="2026-2027-UIE1", qty=3.0)
        batch = self._first_batch()

        page = CounterSalePage()
        try:
            page._hist_date.setDate(QDate.currentDate())
            page._refresh_history()
            page._hist_table.selectRow(0)
            dlg = page._on_edit()
            self.assertIsNotNone(dlg)
            dlg._panel._delete_item(0)
            dlg._panel._entry_bar.item_combo.setCurrentIndex(
                dlg._panel._entry_bar.item_combo.findData(self.item_id)
            )
            dlg._panel._entry_bar.batch_combo.setCurrentIndex(
                dlg._panel._entry_bar.batch_combo.findData(batch["id"])
            )
            dlg._panel._entry_bar.qty_edit.setText("6")
            dlg._panel._on_add_item()
            dlg._panel.paid_edit.setText("60.00")
            dlg._final_save_btn.click()
            self.assertTrue(dlg._panel.was_saved)
        finally:
            page.close()

        logs = [
            r for r in AuditLogDAO.get_audit_logs(module="SALES", action="EDIT")
            if r["doc_id"] == inv_id
        ]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["old_amount"], 30.0)
        self.assertEqual(logs[0]["new_amount"], 60.0)
        self.assertEqual(logs[0]["user_name"], "owner")
        self.assertEqual(logs[0]["user_role"], auth.ROLE_ADMIN)


if __name__ == "__main__":
    unittest.main()
