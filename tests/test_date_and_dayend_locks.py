"""Comprehensive tests for Part 2 Item 1:
- Backdated bill lock (admin-only when signed in + logged in bill_audit_log)
- Future date lock (blocked for ALL users including Admin)
- System clock drift warning banner (non-blocking, > 1 day vs <= 1 day)
- Day-end closed date lock (blocks new, edit, delete for Sale & Purchase)
- Admin unlock with mandatory reason + immutable bill_audit_log entry
- Regression checks: walk-in/named numbering, free-qty, weighted avg, multi-pay,
  H1/NRX, composition mode, header discount.

All tests run strictly against isolated temporary databases via PHARMACY_DB.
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
from database.customer_dao import CustomerDAO
from database.date_lock import (
    BackdatedPermissionError,
    DateLockError,
    DayEndClosedError,
    FutureDateError,
    check_system_date_drift,
)
from database.day_end_dao import DayEndDAO
from database.doctor_dao import DoctorDAO
from database.financial_year import ensure_default_financial_year
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import H1NrxValidationError, SalesDAO
from database.settings_dao import SettingsDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO


class DateAndDayEndLocksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="pms_datelock_")
        cls.db_path = os.path.join(cls._tmpdir.name, "test_datelock.db")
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
                "day_end_closings",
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
            conn.commit()
        finally:
            conn.close()

        SettingsDAO.set_gst_mode("regular")
        ensure_system_ledgers()
        self.admin = auth.create_first_admin("owner", "OwnerPass#2026")
        self.staff = auth.create_user(
            self.admin,
            "staff1",
            "StaffPass#2026",
            auth.ROLE_PHARMACIST_STAFF,
            permissions=["sale_entry", "purchase_entry", "reports", "delete"],
        )

        self.company_id = CompanyDAO.insert("LockCo", "LC")
        self.unit_id = UnitDAO.insert("Strip")
        self.supplier_id = SupplierDAO.insert("Lock Supplier")
        self.customer_id = CustomerDAO.insert("Lock Customer")
        self.doctor_id = DoctorDAO.insert("Dr. Lock")
        self.item_id = ItemDAO.insert(
            item_name="LockTab 500",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="5%",
            mrp=100.0,
            rate=60.0,
        )
        self.h1_item_id = ItemDAO.insert(
            item_name="LockH1 10",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="12%",
            mrp=120.0,
            rate=80.0,
            scheduled="H1",
        )
        self.today = date.today().isoformat()
        self.yesterday = (date.today() - timedelta(days=1)).isoformat()
        self.two_days_ago = (date.today() - timedelta(days=2)).isoformat()
        self.tomorrow = (date.today() + timedelta(days=1)).isoformat()

        # Seed stock on today (unauthenticated legacy call allowed)
        self.seed_pid = self._make_purchase(
            voucher_no="PV-SEED-001",
            voucher_date=self.today,
            batch_no="B-LOCK-1",
            pay_qty=20.0,
            free_qty=2.0,
            rate=60.0,
        )

    def tearDown(self):
        auth.session.logout()
        SettingsDAO.set_gst_mode("regular")

    def _record_msg(self, parent, title, text, *args, **kwargs):
        self._dialogs.append((str(title), str(text)))
        return QMessageBox.Ok

    def _batch(self, item_id: int | None = None, batch_no: str = "B-LOCK-1") -> dict:
        iid = item_id or self.item_id
        for b in StockDAO.get_stock_batches_for_item(iid):
            if b["batch_no"] == batch_no:
                return b
        raise AssertionError(f"Batch {batch_no} not found for item {iid}")

    def _make_purchase(
        self,
        *,
        voucher_no: str,
        voucher_date: str,
        batch_no: str = "B-PUR-1",
        item_id: int | None = None,
        pay_qty: float = 5.0,
        free_qty: float = 0.0,
        rate: float = 60.0,
        mrp: float = 100.0,
        bill_discount: float = 0.0,
        actor: dict | None = None,
        reason: str = "",
    ) -> int:
        iid = item_id or self.item_id
        amt = round(pay_qty * rate, 2)
        net = round(amt - bill_discount, 2)
        return PurchaseDAO.insert_invoice(
            voucher_no=voucher_no,
            voucher_date=voucher_date,
            voucher_time="10:00",
            purchase_type="Cash",
            supplier_id=self.supplier_id,
            invoice_no=f"INV-{voucher_no}",
            invoice_date=voucher_date,
            invoice_net_amount=net,
            bill_discount=bill_discount,
            due_date="",
            total_amount=amt,
            gst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=net,
            round_off=0.0,
            net_amount=net,
            remarks="",
            actor=actor,
            reason=reason,
            items=[
                {
                    "item_id": iid,
                    "pack_size": "10",
                    "pay_qty": pay_qty,
                    "free_qty": free_qty,
                    "batch_no": batch_no,
                    "expiry": "12/29",
                    "rate": rate,
                    "mrp": mrp,
                    "discount": 0.0,
                    "gst_percent": 0.0,
                    "gst_amount": 0.0,
                    "amount": amt,
                    "purchase_rate": rate,
                    "net_rate": rate,
                    "pp": round(((mrp - rate) / rate) * 100.0, 2) if rate else 0.0,
                }
            ],
        )

    def _make_sale(
        self,
        *,
        bill_no: str | None = "2026-2027-501",
        sale_date: str | None = None,
        patient_name: str = "TEST PATIENT",
        customer_id: int | None = None,
        doctor_id: int | None = None,
        item_id: int | None = None,
        batch_no: str = "B-LOCK-1",
        qty: float = 2.0,
        discount: float = 0.0,
        sale_type: str = "Cash",
        cash_amount: float | None = None,
        upi_amount: float | None = None,
        card_amount: float | None = None,
        credit_amount: float | None = None,
        actor: dict | None = None,
        reason: str = "",
        is_composition: bool | None = None,
    ) -> int:
        iid = item_id or self.item_id
        batch = self._batch(iid, batch_no)
        amt = round(qty * 10.0, 2)
        net = round(amt - discount, 2)
        paid = net if credit_amount is None else round(net - credit_amount, 2)
        return SalesDAO.insert_invoice(
            bill_no=bill_no,
            sale_date=sale_date or self.today,
            sale_time="11:00",
            sale_type=sale_type,
            customer_id=self.customer_id if customer_id is None else customer_id,
            patient_name=patient_name,
            doctor_id=self.doctor_id if doctor_id is None else doctor_id,
            discount=discount,
            paid_amount=paid,
            total_amount=amt,
            round_off=0.0,
            net_amount=net,
            remarks="",
            cash_amount=cash_amount,
            upi_amount=upi_amount,
            card_amount=card_amount,
            credit_amount=credit_amount,
            actor=actor,
            reason=reason,
            is_composition=is_composition,
            items=[
                {
                    "item_id": iid,
                    "stock_batch_id": batch["id"],
                    "pack_size": "10",
                    "location": "",
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "mrp": float(batch["mrp"] or 100.0),
                    "sale_qty": qty,
                    "discount_amount": 0.0,
                    "amount": amt,
                }
            ],
        )

    def _update_sale(
        self,
        inv_id: int,
        *,
        sale_date: str,
        bill_no: str = "2026-2027-501",
        qty: float = 3.0,
        actor: dict | None = None,
        reason: str = "",
    ) -> str:
        batch = self._batch()
        amt = round(qty * 10.0, 2)
        return SalesDAO.update_invoice(
            invoice_id=inv_id,
            bill_no=bill_no,
            sale_date=sale_date,
            sale_time="11:30",
            sale_type="Cash",
            customer_id=self.customer_id,
            patient_name="TEST PATIENT",
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=amt,
            total_amount=amt,
            round_off=0.0,
            net_amount=amt,
            remarks="edited",
            actor=actor,
            reason=reason,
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

    def _update_purchase(
        self,
        pid: int,
        *,
        voucher_no: str,
        voucher_date: str,
        batch_no: str = "B-PUR-1",
        pay_qty: float = 6.0,
        actor: dict | None = None,
        reason: str = "",
    ) -> None:
        amt = round(pay_qty * 60.0, 2)
        PurchaseDAO.update_invoice(
            invoice_id=pid,
            voucher_no=voucher_no,
            voucher_date=voucher_date,
            voucher_time="12:00",
            purchase_type="Cash",
            supplier_id=self.supplier_id,
            invoice_no=f"INV-{voucher_no}",
            invoice_date=voucher_date,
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
            remarks="edited",
            actor=actor,
            reason=reason,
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
                    "pp": 66.67,
                }
            ],
        )

    # ==================================================================
    # 1. Backdated bill lock
    # ==================================================================

    def test_01_backdated_sale_and_purchase_blocked_for_staff_allowed_for_admin_with_audit(self):
        # Staff blocked from backdated Sale & Purchase
        self.assertTrue(auth.session.login("staff1", "StaffPass#2026"))
        with self.assertRaises(BackdatedPermissionError):
            self._make_sale(bill_no="2026-2027-BD-S1", sale_date=self.yesterday)
        with self.assertRaises(BackdatedPermissionError):
            self._make_purchase(voucher_no="PV-BD-S1", voucher_date=self.yesterday)

        # Staff also blocked from editing a today bill into a backdated date
        sid_today = self._make_sale(bill_no="2026-2027-BD-S2", sale_date=self.today)
        with self.assertRaises(BackdatedPermissionError):
            self._update_sale(sid_today, bill_no="2026-2027-BD-S2", sale_date=self.yesterday)

        # Admin allowed + logged in immutable bill_audit_log
        auth.session.logout()
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))

        bd_sid = self._make_sale(
            bill_no="2026-2027-BD-A1",
            sale_date=self.yesterday,
            reason="Late bill entry",
        )
        self._update_sale(
            bd_sid,
            bill_no="2026-2027-BD-A1",
            sale_date=self.yesterday,
            qty=4.0,
            reason="Corrected qty",
        )
        bd_pid = self._make_purchase(
            voucher_no="PV-BD-A1",
            voucher_date=self.yesterday,
            batch_no="B-BD-1",
            reason="Supplier bill received late",
        )
        self._update_purchase(
            bd_pid,
            voucher_no="PV-BD-A1",
            voucher_date=self.yesterday,
            batch_no="B-BD-1",
            pay_qty=7.0,
            reason="Rate fix",
        )

        logs = AuditLogDAO.get_audit_logs()
        sale_bd_save = [
            r for r in logs
            if r["module"] == "SALES" and r["action"] == "BACKDATED_SAVE" and r["doc_id"] == bd_sid
        ]
        sale_bd_edit = [
            r for r in logs
            if r["module"] == "SALES" and r["action"] == "BACKDATED_EDIT" and r["doc_id"] == bd_sid
        ]
        pur_bd_save = [
            r for r in logs
            if r["module"] == "PURCHASE" and r["action"] == "BACKDATED_SAVE" and r["doc_id"] == bd_pid
        ]
        pur_bd_edit = [
            r for r in logs
            if r["module"] == "PURCHASE" and r["action"] == "BACKDATED_EDIT" and r["doc_id"] == bd_pid
        ]
        self.assertEqual(len(sale_bd_save), 1)
        self.assertEqual(len(sale_bd_edit), 1)
        self.assertEqual(len(pur_bd_save), 1)
        self.assertEqual(len(pur_bd_edit), 1)
        self.assertEqual(sale_bd_save[0]["user_name"], "owner")
        self.assertIn("Late bill entry", sale_bd_save[0]["reason"])
        self.assertIn("Corrected qty", sale_bd_edit[0]["reason"])
        self.assertIn("Supplier bill received late", pur_bd_save[0]["reason"])
        self.assertIn("Rate fix", pur_bd_edit[0]["reason"])

    # ==================================================================
    # 2. Future date lock (ALL users including Admin!)
    # ==================================================================

    def test_02_future_date_blocked_for_all_users_including_admin(self):
        # Unauthenticated
        self.assertIsNone(auth.session.user)
        with self.assertRaises(FutureDateError):
            self._make_sale(bill_no="2026-2027-FUT-0", sale_date=self.tomorrow)
        with self.assertRaises(FutureDateError):
            self._make_purchase(voucher_no="PV-FUT-0", voucher_date=self.tomorrow)

        # Staff
        self.assertTrue(auth.session.login("staff1", "StaffPass#2026"))
        with self.assertRaises(FutureDateError):
            self._make_sale(bill_no="2026-2027-FUT-1", sale_date=self.tomorrow)
        with self.assertRaises(FutureDateError):
            self._make_purchase(voucher_no="PV-FUT-1", voucher_date=self.tomorrow)

        # Admin (also blocked!)
        auth.session.logout()
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        with self.assertRaises(FutureDateError):
            self._make_sale(bill_no="2026-2027-FUT-2", sale_date=self.tomorrow)
        with self.assertRaises(FutureDateError):
            self._make_purchase(voucher_no="PV-FUT-2", voucher_date=self.tomorrow)

        # Admin edit to future date also blocked
        sid = self._make_sale(bill_no="2026-2027-FUT-E1", sale_date=self.today)
        with self.assertRaises(FutureDateError):
            self._update_sale(sid, bill_no="2026-2027-FUT-E1", sale_date=self.tomorrow)
        pid = self._make_purchase(voucher_no="PV-FUT-E1", voucher_date=self.today, batch_no="B-FUT-1")
        with self.assertRaises(FutureDateError):
            self._update_purchase(pid, voucher_no="PV-FUT-E1", voucher_date=self.tomorrow, batch_no="B-FUT-1")

    # ==================================================================
    # 3. System clock drift warning banner
    # ==================================================================

    def test_03_system_clock_drift_detection_and_banner(self):
        from ui.main_window import PharmacyMainWindow

        # Only today's purchase exists -> diff = 0 -> hidden
        drift_ok = check_system_date_drift(today=date.today())
        self.assertFalse(drift_ok["has_drift"])
        self.assertEqual(drift_ok["abs_diff_days"], 0)

        # Simulate PC date = today + 1 day -> diff = 1 -> still hidden (<= 1)
        drift_1d = check_system_date_drift(today=date.today() + timedelta(days=1))
        self.assertFalse(drift_1d["has_drift"])
        self.assertEqual(drift_1d["abs_diff_days"], 1)

        # Simulate PC date = today + 3 days -> diff = 3 -> drift!
        drift_3d = check_system_date_drift(today=date.today() + timedelta(days=3))
        self.assertTrue(drift_3d["has_drift"])
        self.assertEqual(drift_3d["abs_diff_days"], 3)
        self.assertIn("System date check:", drift_3d["message"])

        # Simulate PC date behind last bill by 2 days -> drift!
        drift_back = check_system_date_drift(today=date.today() - timedelta(days=2))
        self.assertTrue(drift_back["has_drift"])
        self.assertEqual(drift_back["diff_days"], -2)

        # UI banner in PharmacyMainWindow (non-blocking)
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        win = PharmacyMainWindow(initialize_database=False)
        try:
            QApplication.processEvents()
            # diff 0 -> hidden
            win.refresh_system_date_drift_banner(today=date.today(), force_show=True)
            self.assertTrue(win._date_drift_banner.isHidden())

            # diff 5 days -> shown & non-blocking
            win.refresh_system_date_drift_banner(
                today=date.today() + timedelta(days=5), force_show=True
            )
            self.assertFalse(win._date_drift_banner.isHidden())
            self.assertIn("5 days", win._date_drift_banner.message_label.text())

            # Dismiss hides it
            win._date_drift_banner.dismiss_btn.click()
            self.assertTrue(win._date_drift_banner.isHidden())
        finally:
            win.close()

    # ==================================================================
    # 4. Day-end closed date lock (new / edit / delete) & admin unlock
    # ==================================================================

    def test_04_day_end_closed_blocks_sale_and_purchase_new_edit_delete(self):
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        sid = self._make_sale(bill_no="2026-2027-DE-S1", sale_date=self.today)
        pid = self._make_purchase(voucher_no="PV-DE-P1", voucher_date=self.today, batch_no="B-DE-1")

        # Close Day End
        DayEndDAO.close_day(self.today, note="Evening closing", actor=auth.session.user)
        self.assertTrue(DayEndDAO.is_date_closed(self.today))

        # Even ADMIN is blocked from NEW, EDIT, DELETE on closed date
        with self.assertRaises(DayEndClosedError):
            self._make_sale(bill_no="2026-2027-DE-S2", sale_date=self.today)
        with self.assertRaises(DayEndClosedError):
            self._update_sale(sid, bill_no="2026-2027-DE-S1", sale_date=self.today, qty=3.0)
        with self.assertRaises(DayEndClosedError):
            self._update_sale(sid, bill_no="2026-2027-DE-S1", sale_date=self.yesterday, qty=3.0)
        with self.assertRaises(DayEndClosedError):
            SalesDAO.delete_invoice(sid, reason="Should fail")

        with self.assertRaises(DayEndClosedError):
            self._make_purchase(voucher_no="PV-DE-P2", voucher_date=self.today, batch_no="B-DE-2")
        with self.assertRaises(DayEndClosedError):
            self._update_purchase(pid, voucher_no="PV-DE-P1", voucher_date=self.today, batch_no="B-DE-1", pay_qty=8.0)
        with self.assertRaises(DayEndClosedError):
            self._update_purchase(pid, voucher_no="PV-DE-P1", voucher_date=self.yesterday, batch_no="B-DE-1", pay_qty=8.0)
        with self.assertRaises(DayEndClosedError):
            PurchaseDAO.delete_invoice(pid, actor=self.admin, reason="Should fail")

        # Staff cannot unlock!
        auth.session.logout()
        self.assertTrue(auth.session.login("staff1", "StaffPass#2026"))
        with self.assertRaises(auth.PermissionDenied):
            DayEndDAO.unlock_day(self.today, reason="Staff try", actor=auth.session.user)

        # Unauthenticated cannot unlock!
        auth.session.logout()
        with self.assertRaises(auth.PermissionDenied):
            DayEndDAO.unlock_day(self.today, reason="Anon try", actor=None)

        # Admin unlock rejects blank / whitespace reason
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        with self.assertRaises(DateLockError):
            DayEndDAO.unlock_day(self.today, reason="   \t ", actor=auth.session.user)
        self.assertTrue(DayEndDAO.is_date_closed(self.today))

        # Admin unlock with valid reason succeeds, logs to immutable bill_audit_log, re-enables ops
        DayEndDAO.unlock_day(
            self.today, reason="Missed emergency night bill", actor=auth.session.user
        )
        self.assertFalse(DayEndDAO.is_date_closed(self.today))

        unlock_logs = [
            r for r in AuditLogDAO.get_audit_logs(module="DAY_END", action="DAY_END_UNLOCK")
            if r["doc_no"] == self.today
        ]
        self.assertEqual(len(unlock_logs), 1)
        self.assertEqual(unlock_logs[0]["user_name"], "owner")
        self.assertEqual(unlock_logs[0]["reason"], "Missed emergency night bill")

        # Audit log row is immutable
        conn = get_connection()
        try:
            with self.assertRaisesRegex(sqlite3.DatabaseError, "Audit log is immutable"):
                conn.execute(
                    "UPDATE bill_audit_log SET reason = 'Tampered' WHERE id = ?",
                    (unlock_logs[0]["id"],),
                )
        finally:
            conn.close()

        # Operations work again after unlock
        self._update_sale(sid, bill_no="2026-2027-DE-S1", sale_date=self.today, qty=3.0)
        SalesDAO.delete_invoice(sid, reason="Removed after unlock")
        self._update_purchase(pid, voucher_no="PV-DE-P1", voucher_date=self.today, batch_no="B-DE-1", pay_qty=8.0)
        PurchaseDAO.delete_invoice(pid, actor=self.admin, reason="Removed after unlock")

    # ==================================================================
    # 5. Day End UI close / admin-only unlock dialog
    # ==================================================================

    def test_05_day_end_ui_close_and_admin_only_unlock(self):
        from screens.day_end import DayEndPage, _UnlockDayEndDialog

        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        page = DayEndPage()
        try:
            page._date.setDate(QDate.currentDate())
            self.assertEqual(page._status_badge.text(), "OPEN")
            self.assertTrue(page._close_day_btn.isEnabled())
            self.assertTrue(page._unlock_day_btn.isHidden())

            # Close Day via UI
            page._on_close_day()
            self.assertTrue(DayEndDAO.is_date_closed(self.today))
            self.assertIn("CLOSED", page._status_badge.text())
            self.assertFalse(page._close_day_btn.isEnabled())
            self.assertFalse(page._unlock_day_btn.isHidden())

            # Switch to staff -> Unlock button hidden & blocked
            auth.session.logout()
            self.assertTrue(auth.session.login("staff1", "StaffPass#2026"))
            page.refresh_permissions()
            self.assertTrue(page._unlock_day_btn.isHidden())
            page._on_unlock_day()
            self.assertTrue(DayEndDAO.is_date_closed(self.today))

            # Switch back to admin -> blank reason rejected inside dialog
            auth.session.logout()
            self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
            page.refresh_permissions()
            dlg = _UnlockDayEndDialog(self.today)
            dlg.reason_edit.setText("   ")
            dlg._on_confirm()
            self.assertNotEqual(dlg.result(), QDialog.Accepted)

            # Accept with valid reason via UI
            with mock.patch.object(_UnlockDayEndDialog, "exec", return_value=QDialog.Accepted), \
                 mock.patch.object(_UnlockDayEndDialog, "reason", return_value="Owner correction"):
                page._on_unlock_day()
            self.assertFalse(DayEndDAO.is_date_closed(self.today))
            self.assertEqual(page._status_badge.text(), "OPEN")
        finally:
            page.close()

    # ==================================================================
    # 6. Counter Sale & Purchase UI date lock checks
    # ==================================================================

    def test_06_counter_sale_and_purchase_ui_block_future_backdated_and_closed(self):
        from screens.counter_sale import CounterSalePage
        from screens.purchase_invoice import PurchaseInvoicePage, _InvoiceDialog

        self.assertTrue(auth.session.login("staff1", "StaffPass#2026"))
        cs = CounterSalePage()
        try:
            cs._sale_panel.sale_date.setDate(QDate.currentDate().addDays(1))
            self._dialogs.clear()
            self.assertFalse(cs._sale_panel._validate_for_commit())
            self.assertTrue(any("Future date" in msg for _, msg in self._dialogs))

            cs._sale_panel.sale_date.setDate(QDate.currentDate().addDays(-1))
            self._dialogs.clear()
            self.assertFalse(cs._sale_panel._validate_for_commit())
            self.assertTrue(any("Backdated" in msg for _, msg in self._dialogs))
        finally:
            cs.close()

        pi_page = PurchaseInvoicePage()
        dlg = _InvoiceDialog(pi_page)
        try:
            dlg.voucher_date.setDate(QDate.currentDate().addDays(1))
            self._dialogs.clear()
            dlg._on_save()
            self.assertTrue(any("Future date" in msg for _, msg in self._dialogs))

            dlg.voucher_date.setDate(QDate.currentDate().addDays(-1))
            self._dialogs.clear()
            dlg._on_save()
            self.assertTrue(any("Backdated" in msg for _, msg in self._dialogs))
        finally:
            dlg.close()
            pi_page.close()

        # Closed date blocks edit/delete on Counter Sale & Purchase UI early
        auth.session.logout()
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        sid = self._make_sale(bill_no="2026-2027-UILOCK-1", sale_date=self.today)
        DayEndDAO.close_day(self.today, actor=auth.session.user)

        cs2 = CounterSalePage()
        try:
            cs2._hist_date.setDate(QDate.currentDate())
            cs2._refresh_history()
            cs2._hist_table.selectRow(0)
            self._dialogs.clear()
            self.assertIsNone(cs2._on_edit())
            self.assertTrue(any("Day End is closed" in msg for _, msg in self._dialogs))

            self._dialogs.clear()
            cs2._on_delete()
            self.assertTrue(any("Day End is closed" in msg for _, msg in self._dialogs))
            self.assertIsNotNone(SalesDAO.get_by_id(sid))
        finally:
            cs2.close()

        pi2 = PurchaseInvoicePage()
        try:
            pi2._refresh_history()
            for row in range(pi2._hist_table.rowCount()):
                it = pi2._hist_table.item(row, 0)
                if it is not None and it.data(Qt.UserRole) == self.seed_pid:
                    pi2._hist_table.selectRow(row)
                    break
            self._dialogs.clear()
            pi2._on_edit()
            self.assertTrue(any("Day End is closed" in msg for _, msg in self._dialogs))

            self._dialogs.clear()
            pi2._on_delete()
            self.assertTrue(any("Day End is closed" in msg for _, msg in self._dialogs))
            self.assertIsNotNone(PurchaseDAO.get_by_id(self.seed_pid))
        finally:
            pi2.close()

    # ==================================================================
    # 7. Preserve existing core invariants
    # ==================================================================

    def test_07_preserve_walkin_named_freeqty_weightedavg_multipay_h1_comp_hdrdisc(self):
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))

        # Free qty + weighted average on same batch (seeded: 20 pay + 2 free = 220 loose @ 60.0)
        self._make_purchase(
            voucher_no="PV-WAVG-1",
            voucher_date=self.today,
            batch_no="B-LOCK-1",
            pay_qty=10.0,
            free_qty=2.0,
            rate=90.0,
        )
        batch = self._batch()
        self.assertAlmostEqual(batch["stock_qty"], 340.0, places=2)
        expected_wavg = round((220.0 * 60.0 + 120.0 * 90.0) / 340.0, 2)
        self.assertAlmostEqual(batch["net_rate"], expected_wavg, places=2)

        # Walk-in sale keeps blank bill_no; named sale gets FY sequential bill_no
        walkin_id = self._make_sale(
            bill_no=None,
            sale_date=self.today,
            patient_name="",
            qty=1.0,
        )
        self.assertEqual(SalesDAO.get_by_id(walkin_id)["bill_no"], "")

        named_id = self._make_sale(
            bill_no=None,
            sale_date=self.today,
            patient_name="RAMESH SHARMA",
            qty=5.0,
            discount=5.0,
            sale_type="Split",
            cash_amount=20.0,
            upi_amount=15.0,
            card_amount=10.0,
            credit_amount=0.0,
        )
        named_inv = SalesDAO.get_by_id(named_id)
        self.assertTrue(named_inv["bill_no"].endswith("-001"))
        self.assertAlmostEqual(named_inv["cash_amount"], 20.0, places=2)
        self.assertAlmostEqual(named_inv["upi_amount"], 15.0, places=2)
        self.assertAlmostEqual(named_inv["card_amount"], 10.0, places=2)
        # Header discount distributed to line
        named_items = SalesDAO.get_invoice_items(named_id)
        self.assertAlmostEqual(named_items[0]["header_discount_share"], 5.0, places=2)

        # H1/NRX requires patient + doctor
        self._make_purchase(
            voucher_no="PV-H1-1",
            voucher_date=self.today,
            item_id=self.h1_item_id,
            batch_no="B-H1-1",
            pay_qty=5.0,
            rate=80.0,
            mrp=120.0,
        )
        with self.assertRaises(H1NrxValidationError):
            self._make_sale(
                bill_no=None,
                sale_date=self.today,
                item_id=self.h1_item_id,
                batch_no="B-H1-1",
                patient_name="WALKIN",
                qty=1.0,
            )

        # Composition mode sale stores 0 GST and is_composition=1
        comp_id = self._make_sale(
            bill_no=None,
            sale_date=self.today,
            patient_name="COMP PATIENT",
            qty=2.0,
            is_composition=True,
        )
        comp_inv = SalesDAO.get_by_id(comp_id)
        self.assertEqual(comp_inv["is_composition"], 1)
        self.assertAlmostEqual(comp_inv["total_gst_amount"], 0.0, places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
