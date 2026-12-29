"""Comprehensive tests for Part-2 Item 2: GST Filed Period Lock.

All tests run exclusively against isolated temporary databases via PHARMACY_DB.
"""

from __future__ import annotations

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

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from database import auth
from database.account_roles import ensure_system_ledgers
from database.audit_log_dao import AuditLogDAO
from database.backup_restore import EXPECTED_TABLES
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import CreditNoteDAO
from database.customer_dao import CustomerDAO
from database.debit_note_dao import DebitNoteDAO
from database.doctor_dao import DoctorDAO
from database.financial_year import ensure_default_financial_year
from database.gst_period_lock import (
    STATUS_FILED,
    STATUS_UNFILED,
    GstPeriodLockedError,
    assert_period_not_filed,
    get_period_status,
    is_date_in_filed_period,
    list_periods,
    mark_period_filed,
    unfile_period,
)
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO


def _prev_month_date() -> tuple[str, str]:
    """Return ``(period_ym, mid_date_iso)`` for the previous calendar month."""
    first_this = date.today().replace(day=1)
    last_prev = first_this - timedelta(days=1)
    mid_prev = last_prev.replace(day=15)
    return mid_prev.strftime("%Y-%m"), mid_prev.isoformat()


class GstFiledPeriodLockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="pms_gst_lock_")
        cls.db_path = os.path.join(cls._tmpdir.name, "test_gst_lock.db")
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
                "gst_filed_periods",
                "auth_audit_log",
                "app_user_permissions",
                "app_users",
            ):
                conn.execute(f"DELETE FROM {tbl}")
            conn.commit()
        finally:
            conn.close()

        ensure_system_ledgers()
        self.admin = auth.create_first_admin("owner", "OwnerPass#2026")
        self.staff = auth.create_user(
            self.admin,
            "staff_gst",
            "StaffPass#2026",
            auth.ROLE_PHARMACIST_STAFF,
            permissions=["sale_entry", "purchase_entry", "reports", "delete"],
        )

        self.filed_ym, self.filed_date = _prev_month_date()
        self.open_date = date.today().isoformat()
        self.open_ym = date.today().strftime("%Y-%m")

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
            tax_structure="12%",
            mrp=100.0,
            rate=60.0,
        )
        # Seed initial stock in open month so open-month tests work cleanly
        self.open_purchase_id = self._create_purchase(
            voucher_no="PV-OPEN-SEED",
            voucher_date=self.open_date,
            batch_no="B-LOCK-1",
            pay_qty=50.0,
        )

    def tearDown(self):
        auth.session.logout()

    def _record_msg(self, parent, title, text, *args, **kwargs):
        self._dialogs.append((str(title), str(text)))
        return QMessageBox.Ok

    def _batch(self, batch_no: str = "B-LOCK-1") -> dict:
        for b in StockDAO.get_stock_batches_for_item(self.item_id):
            if b["batch_no"] == batch_no:
                return b
        raise AssertionError(f"Batch {batch_no} not found")

    def _create_purchase(
        self,
        *,
        voucher_no: str,
        voucher_date: str,
        batch_no: str = "B-LOCK-1",
        pay_qty: float = 10.0,
    ) -> int:
        amt = round(pay_qty * 60.0, 2)
        return PurchaseDAO.insert_invoice(
            voucher_no=voucher_no,
            voucher_date=voucher_date,
            voucher_time="10:00",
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

    def _create_sale(
        self,
        *,
        bill_no: str,
        sale_date: str,
        qty: float = 4.0,
    ) -> int:
        batch = self._batch()
        amt = round(qty * 10.0, 2)
        return SalesDAO.insert_invoice(
            bill_no=bill_no,
            sale_date=sale_date,
            sale_time="11:00",
            sale_type="Cash",
            customer_id=self.customer_id,
            patient_name="LOCK PATIENT",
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

    def _create_credit_note(
        self,
        *,
        voucher_no: str,
        voucher_date: str,
        cn_date: str | None = None,
        qty: float = 2.0,
    ) -> int:
        batch = self._batch()
        amt = round(qty * 10.0, 2)
        return CreditNoteDAO.insert_credit_note(
            {
                "voucher_no": voucher_no,
                "voucher_date": voucher_date,
                "voucher_time": "12:00",
                "cn_date": cn_date if cn_date is not None else voucher_date,
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "total_amount": amt,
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
                    "return_qty": qty,
                    "less_amount": 0.0,
                    "amount": amt,
                    "return_reason": "Sales Return",
                    "price_factor": 1.0,
                }
            ],
        )

    def _create_debit_note(
        self,
        *,
        voucher_no: str,
        voucher_date: str,
        dn_date: str | None = None,
        qty: float = 2.0,
    ) -> int:
        batch = self._batch()
        amt = round(qty * 60.0, 2)
        return DebitNoteDAO.insert_debit_note(
            {
                "voucher_no": voucher_no,
                "voucher_date": voucher_date,
                "voucher_time": "12:30",
                "dn_date": dn_date if dn_date is not None else voucher_date,
                "dn_type": "Supplier",
                "supplier_id": self.supplier_id,
                "total_amount": amt,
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
                    "return_qty": qty,
                    "free_qty": 0.0,
                    "less_amount": 0.0,
                    "amount": amt,
                    "return_reason": "Purchase Return",
                    "price_factor": 1.0,
                    "is_pack_qty": False,
                }
            ],
        )

    # ── 1. Schema & Admin Mark Filed ──────────────────────────────────

    def test_01_schema_and_mark_filed_persists_and_audits(self):
        self.assertIn("gst_filed_periods", EXPECTED_TABLES)
        self.assertFalse(is_date_in_filed_period(self.filed_date))
        self.assertEqual(get_period_status(self.filed_ym)["status"], STATUS_UNFILED)

        row = mark_period_filed(
            self.filed_ym, actor=self.admin, notes="GSTR-3B filed via CA"
        )
        self.assertEqual(row["period_ym"], self.filed_ym)
        self.assertEqual(row["status"], STATUS_FILED)
        self.assertEqual(row["filed_by"], "owner")
        self.assertRegex(row["filed_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(row["notes"], "GSTR-3B filed via CA")

        # Lookup works with ISO date, timestamp, DMY, and YYYY-MM
        self.assertTrue(is_date_in_filed_period(self.filed_date))
        self.assertTrue(is_date_in_filed_period(f"{self.filed_date} 14:22:00"))
        dmy = date.fromisoformat(self.filed_date).strftime("%d/%m/%Y")
        self.assertTrue(is_date_in_filed_period(dmy))
        self.assertTrue(is_date_in_filed_period(self.filed_ym))
        self.assertFalse(is_date_in_filed_period(self.open_date))
        self.assertFalse(is_date_in_filed_period(""))

        self.assertEqual(len(list_periods(filed_only=True)), 1)

        logs = [
            r for r in AuditLogDAO.get_audit_logs(
                module="GST_PERIOD", action="FILE", actor=self.admin
            )
            if r["doc_no"] == self.filed_ym
        ]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["user_name"], "owner")
        self.assertEqual(logs[0]["user_role"], auth.ROLE_ADMIN)
        self.assertEqual(logs[0]["reason"], "GSTR-3B filed via CA")

    # ── 2. Non-admin / unauthenticated blocked ────────────────────────

    def test_02_non_admin_cannot_mark_filed_or_unfile(self):
        # Unauthenticated
        with self.assertRaises(auth.PermissionDenied):
            mark_period_filed(self.filed_ym)
        with self.assertRaises(auth.PermissionDenied):
            unfile_period(self.filed_ym, reason="Trying unauthenticated")

        # Logged-in staff (even with Reports + Delete ticked)
        self.assertTrue(auth.session.login("staff_gst", "StaffPass#2026"))
        with self.assertRaises(auth.PermissionDenied):
            mark_period_filed(self.filed_ym)
        with self.assertRaises(auth.PermissionDenied):
            mark_period_filed(self.filed_ym, actor=self.staff)

        # Admin files it, then staff tries to unfile
        mark_period_filed(self.filed_ym, actor=self.admin)
        with self.assertRaises(auth.PermissionDenied):
            unfile_period(self.filed_ym, reason="Staff attempt")
        with self.assertRaises(auth.PermissionDenied):
            unfile_period(self.filed_ym, reason="Staff attempt", actor=self.staff)

        self.assertEqual(get_period_status(self.filed_ym)["status"], STATUS_FILED)

    # ── 3. Sales & Purchase locked in filed month ─────────────────────

    def test_03_sales_and_purchase_blocked_on_filed_month(self):
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        sale_id = self._create_sale(bill_no="LOCK-S1", sale_date=self.filed_date, qty=4.0)
        pur_id = self._create_purchase(
            voucher_no="PV-LOCK-1", voucher_date=self.filed_date, pay_qty=5.0
        )
        open_sale_id = self._create_sale(bill_no="OPEN-S1", sale_date=self.open_date, qty=2.0)

        mark_period_filed(self.filed_ym, actor=self.admin)
        batch = self._batch()

        # Exact clear message check
        with self.assertRaises(GstPeriodLockedError) as ctx:
            assert_period_not_filed(self.filed_date, action="edit")
        self.assertIn(self.filed_ym, str(ctx.exception))
        self.assertIn("Credit/Debit Note", str(ctx.exception))

        # Brand-new backdated Sale blocked
        with self.assertRaises(GstPeriodLockedError):
            self._create_sale(bill_no="LOCK-S2", sale_date=self.filed_date, qty=1.0)

        # Edit existing Sale in filed month blocked (even when attempting to change date to open month)
        with self.assertRaises(GstPeriodLockedError):
            SalesDAO.update_invoice(
                invoice_id=sale_id,
                bill_no="LOCK-S1",
                sale_date=self.open_date,
                sale_time="11:30",
                sale_type="Cash",
                customer_id=self.customer_id,
                patient_name="LOCK PATIENT",
                doctor_id=self.doctor_id,
                discount=0.0,
                paid_amount=60.0,
                total_amount=60.0,
                round_off=0.0,
                net_amount=60.0,
                remarks="attempted move",
                items=[
                    {
                        "item_id": self.item_id,
                        "stock_batch_id": batch["id"],
                        "pack_size": "10",
                        "location": "",
                        "batch_no": batch["batch_no"],
                        "expiry": batch["expiry"],
                        "mrp": 100.0,
                        "sale_qty": 6.0,
                        "discount_amount": 0.0,
                        "amount": 60.0,
                    }
                ],
            )

        # Moving an OPEN sale INTO a filed month blocked
        with self.assertRaises(GstPeriodLockedError):
            SalesDAO.update_invoice(
                invoice_id=open_sale_id,
                bill_no="OPEN-S1",
                sale_date=self.filed_date,
                sale_time="11:30",
                sale_type="Cash",
                customer_id=self.customer_id,
                patient_name="LOCK PATIENT",
                doctor_id=self.doctor_id,
                discount=0.0,
                paid_amount=20.0,
                total_amount=20.0,
                round_off=0.0,
                net_amount=20.0,
                remarks="attempted backdate",
                items=[
                    {
                        "item_id": self.item_id,
                        "stock_batch_id": batch["id"],
                        "pack_size": "10",
                        "location": "",
                        "batch_no": batch["batch_no"],
                        "expiry": batch["expiry"],
                        "mrp": 100.0,
                        "sale_qty": 2.0,
                        "discount_amount": 0.0,
                        "amount": 20.0,
                    }
                ],
            )

        # Delete existing Sale in filed month blocked
        with self.assertRaises(GstPeriodLockedError):
            SalesDAO.delete_invoice(sale_id, reason="Should fail")
        self.assertIsNotNone(SalesDAO.get_by_id(sale_id))

        # Brand-new backdated Purchase blocked
        with self.assertRaises(GstPeriodLockedError):
            self._create_purchase(
                voucher_no="PV-LOCK-2", voucher_date=self.filed_date, pay_qty=3.0
            )

        # Edit existing Purchase in filed month blocked
        with self.assertRaises(GstPeriodLockedError):
            PurchaseDAO.update_invoice(
                invoice_id=pur_id,
                voucher_no="PV-LOCK-1",
                voucher_date=self.filed_date,
                voucher_time="10:30",
                purchase_type="Cash",
                supplier_id=self.supplier_id,
                invoice_no="INV-PV-LOCK-1",
                invoice_date=self.filed_date,
                invoice_net_amount=360.0,
                bill_discount=0.0,
                due_date="",
                total_amount=360.0,
                gst_amount=0.0,
                debit_note_amount=0.0,
                other_amount=0.0,
                paid_amount=360.0,
                round_off=0.0,
                net_amount=360.0,
                remarks="attempted edit",
                items=[
                    {
                        "item_id": self.item_id,
                        "pack_size": "10",
                        "pay_qty": 6.0,
                        "free_qty": 0.0,
                        "batch_no": "B-LOCK-1",
                        "expiry": "12/29",
                        "rate": 60.0,
                        "mrp": 100.0,
                        "discount": 0.0,
                        "gst_percent": 0.0,
                        "gst_amount": 0.0,
                        "amount": 360.0,
                        "purchase_rate": 60.0,
                        "net_rate": 60.0,
                        "pp": 60.0,
                    }
                ],
            )

        # Moving an OPEN Purchase INTO a filed month blocked
        with self.assertRaises(GstPeriodLockedError):
            PurchaseDAO.update_invoice(
                invoice_id=self.open_purchase_id,
                voucher_no="PV-OPEN-SEED",
                voucher_date=self.filed_date,
                voucher_time="10:00",
                purchase_type="Cash",
                supplier_id=self.supplier_id,
                invoice_no="INV-PV-OPEN-SEED",
                invoice_date=self.filed_date,
                invoice_net_amount=3000.0,
                bill_discount=0.0,
                due_date="",
                total_amount=3000.0,
                gst_amount=0.0,
                debit_note_amount=0.0,
                other_amount=0.0,
                paid_amount=3000.0,
                round_off=0.0,
                net_amount=3000.0,
                remarks="",
                items=[
                    {
                        "item_id": self.item_id,
                        "pack_size": "10",
                        "pay_qty": 50.0,
                        "free_qty": 0.0,
                        "batch_no": "B-LOCK-1",
                        "expiry": "12/29",
                        "rate": 60.0,
                        "mrp": 100.0,
                        "discount": 0.0,
                        "gst_percent": 0.0,
                        "gst_amount": 0.0,
                        "amount": 3000.0,
                        "purchase_rate": 60.0,
                        "net_rate": 60.0,
                        "pp": 60.0,
                    }
                ],
            )

        # Delete existing Purchase in filed month blocked
        with self.assertRaises(GstPeriodLockedError):
            PurchaseDAO.delete_invoice(pur_id, actor=self.admin, reason="Should fail")
        self.assertIsNotNone(PurchaseDAO.get_by_id(pur_id))

    # ── 4. Credit/Debit Notes open month allowed; filed month locked ──

    def test_04_notes_allowed_in_open_month_but_locked_in_filed_month(self):
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))

        # Seed CN & DN in previous month before filing it
        filed_cn_id = self._create_credit_note(
            voucher_no="CN-FILED-1", voucher_date=self.filed_date
        )
        filed_dn_id = self._create_debit_note(
            voucher_no="DN-FILED-1", voucher_date=self.filed_date
        )
        # Also test cn_date/dn_date in filed month even if voucher_date is open
        mixed_cn_id = self._create_credit_note(
            voucher_no="CN-MIXED-1",
            voucher_date=self.open_date,
            cn_date=self.filed_date,
        )

        mark_period_filed(self.filed_ym, actor=self.admin)

        # Creating NEW CN & DN in the current OPEN month MUST succeed!
        open_cn_id = self._create_credit_note(
            voucher_no="CN-OPEN-1", voucher_date=self.open_date
        )
        open_dn_id = self._create_debit_note(
            voucher_no="DN-OPEN-1", voucher_date=self.open_date
        )
        self.assertIsNotNone(CreditNoteDAO.get_by_id(open_cn_id))
        self.assertIsNotNone(DebitNoteDAO.get_by_id(open_dn_id))

        # Editing/deleting CN & DN whose own voucher_date/cn_date/dn_date is FILED is blocked
        batch = self._batch()
        cn_item = [
            {
                "item_id": self.item_id,
                "stock_batch_id": batch["id"],
                "batch_no": batch["batch_no"],
                "expiry": batch["expiry"],
                "pack_size": "10",
                "rate": 10.0,
                "mrp": 100.0,
                "return_qty": 3.0,
                "less_amount": 0.0,
                "amount": 30.0,
                "return_reason": "Sales Return",
                "price_factor": 1.0,
            }
        ]
        dn_item = [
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
                "return_reason": "Purchase Return",
                "price_factor": 1.0,
                "is_pack_qty": False,
            }
        ]

        with self.assertRaises(GstPeriodLockedError):
            CreditNoteDAO.update_credit_note(
                filed_cn_id,
                {
                    "voucher_no": "CN-FILED-1",
                    "voucher_date": self.filed_date,
                    "cn_date": self.filed_date,
                    "customer_id": self.customer_id,
                    "total_amount": 30.0,
                },
                cn_item,
            )
        with self.assertRaises(GstPeriodLockedError):
            CreditNoteDAO.delete_credit_note(filed_cn_id, reason="Should fail")
        with self.assertRaises(GstPeriodLockedError):
            CreditNoteDAO.delete_credit_note(mixed_cn_id, reason="Should fail")

        with self.assertRaises(GstPeriodLockedError):
            DebitNoteDAO.update_debit_note(
                filed_dn_id,
                {
                    "voucher_no": "DN-FILED-1",
                    "voucher_date": self.filed_date,
                    "dn_date": self.filed_date,
                    "supplier_id": self.supplier_id,
                    "total_amount": 180.0,
                },
                dn_item,
            )
        with self.assertRaises(GstPeriodLockedError):
            DebitNoteDAO.delete_debit_note(filed_dn_id, reason="Should fail")

    # ── 5. Unfile requires reason, logs, and re-opens editing ─────────

    def test_05_unfile_validation_audit_and_reopen(self):
        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        sale_id = self._create_sale(bill_no="UNF-S1", sale_date=self.filed_date, qty=3.0)

        # Cannot unfile a period that isn't filed
        with self.assertRaises(ValueError):
            unfile_period(self.filed_ym, reason="Not filed yet", actor=self.admin)

        mark_period_filed(self.filed_ym, actor=self.admin)

        # Blank / whitespace reasons blocked
        for bad_reason in ("", "   ", "\t\n"):
            with self.assertRaises(ValueError):
                unfile_period(self.filed_ym, reason=bad_reason, actor=self.admin)
        self.assertTrue(is_date_in_filed_period(self.filed_date))

        # Valid reason unfiles, audits, and re-opens editing
        unfiled = unfile_period(
            self.filed_ym,
            reason="Revised GSTR-3B approved by CA",
            actor=self.admin,
        )
        self.assertEqual(unfiled["status"], STATUS_UNFILED)
        self.assertEqual(unfiled["unfiled_by"], "owner")
        self.assertEqual(unfiled["unfile_reason"], "Revised GSTR-3B approved by CA")
        self.assertFalse(is_date_in_filed_period(self.filed_date))

        unfile_logs = [
            r for r in AuditLogDAO.get_audit_logs(
                module="GST_PERIOD", action="UNFILE", actor=self.admin
            )
            if r["doc_no"] == self.filed_ym
        ]
        self.assertEqual(len(unfile_logs), 1)
        self.assertEqual(unfile_logs[0]["reason"], "Revised GSTR-3B approved by CA")
        self.assertEqual(unfile_logs[0]["user_name"], "owner")

        # Editing & deleting the sale in that month now succeeds!
        batch = self._batch()
        SalesDAO.update_invoice(
            invoice_id=sale_id,
            bill_no="UNF-S1",
            sale_date=self.filed_date,
            sale_time="11:30",
            sale_type="Cash",
            customer_id=self.customer_id,
            patient_name="LOCK PATIENT",
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=50.0,
            total_amount=50.0,
            round_off=0.0,
            net_amount=50.0,
            remarks="reopened edit",
            reason="Revised bill after unfile",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": batch["id"],
                    "pack_size": "10",
                    "location": "",
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "mrp": 100.0,
                    "sale_qty": 5.0,
                    "discount_amount": 0.0,
                    "amount": 50.0,
                }
            ],
        )
        SalesDAO.delete_invoice(sale_id, reason="Cleanup after unfile test")
        self.assertIsNone(SalesDAO.get_by_id(sale_id))

        # Can also re-file the same period cleanly
        refiled = mark_period_filed(
            self.filed_ym, actor=self.admin, notes="Re-filed after revision"
        )
        self.assertEqual(refiled["status"], STATUS_FILED)
        self.assertTrue(is_date_in_filed_period(self.filed_date))

    # ── 6. GST Report UI controls & role enforcement ──────────────────

    def test_06_gst_report_ui_controls_and_admin_only_buttons(self):
        from screens.gst_report import GSTReportPage, UnfileReasonDialog

        # Staff sees status read-only with buttons hidden & disabled
        self.assertTrue(auth.session.login("staff_gst", "StaffPass#2026"))
        page = GSTReportPage()
        try:
            page.set_period_month(self.filed_ym)
            self.assertEqual(page.period_status_badge.text(), "OPEN")
            self.assertFalse(page.mark_filed_btn.isVisible())
            self.assertFalse(page.unfile_period_btn.isVisible())
            self.assertFalse(page.mark_filed_btn.isEnabled())
            self.assertFalse(page.unfile_period_btn.isEnabled())

            # Admin logs in -> buttons visible, Mark Filed enabled
            self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
            page.refresh_permissions()
            self.assertFalse(page.mark_filed_btn.isHidden())
            self.assertFalse(page.unfile_period_btn.isHidden())
            self.assertTrue(page.mark_filed_btn.isEnabled())
            self.assertFalse(page.unfile_period_btn.isEnabled())

            # Click Mark Filed
            page._on_mark_period_filed()
            self.assertIn("FILED", page.period_status_badge.text())
            self.assertIn("owner", page.period_status_badge.text())
            self.assertFalse(page.mark_filed_btn.isEnabled())
            self.assertTrue(page.unfile_period_btn.isEnabled())

            # Switch back to staff -> sees FILED badge read-only, buttons hidden/disabled
            self.assertTrue(auth.session.login("staff_gst", "StaffPass#2026"))
            page.refresh_permissions()
            self.assertIn("FILED", page.period_status_badge.text())
            self.assertIn("owner", page.period_status_badge.text())
            self.assertFalse(page.mark_filed_btn.isVisible())
            self.assertFalse(page.unfile_period_btn.isVisible())

            # Blank reason blocked in UnfileReasonDialog
            self._dialogs.clear()
            dlg = UnfileReasonDialog(self.filed_ym)
            dlg.reason_edit.setText("   ")
            dlg._on_confirm()
            self.assertNotEqual(dlg.result(), QDialog.Accepted)
            self.assertTrue(any(t == "Unfile Reason Required" for t, _ in self._dialogs))

            # Admin unfiles via UI button
            self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
            page.refresh_permissions()
            with mock.patch.object(UnfileReasonDialog, "exec", return_value=QDialog.Accepted), \
                 mock.patch.object(UnfileReasonDialog, "reason", return_value="CA amendment"):
                page._on_unfile_period()
            self.assertEqual(page.period_status_badge.text(), "OPEN")
            self.assertTrue(page.mark_filed_btn.isEnabled())
            self.assertFalse(page.unfile_period_btn.isEnabled())
        finally:
            page.close()

    # ── 7. Transaction UI screens block edit/delete in filed month ────

    def test_07_transaction_ui_blocks_edit_and_delete_in_filed_month(self):
        from screens.counter_sale import CounterSalePage
        from screens.credit_note import CreditNotePage
        from screens.debit_note import DebitNotePage
        from screens.purchase_invoice import PurchaseInvoicePage

        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        sale_id = self._create_sale(bill_no="UILOCK-S1", sale_date=self.filed_date, qty=2.0)
        pur_id = self._create_purchase(
            voucher_no="PV-UILOCK-1", voucher_date=self.filed_date, pay_qty=3.0
        )
        cn_id = self._create_credit_note(
            voucher_no="CN-UILOCK-1", voucher_date=self.filed_date
        )
        dn_id = self._create_debit_note(
            voucher_no="DN-UILOCK-1", voucher_date=self.filed_date
        )
        mark_period_filed(self.filed_ym, actor=self.admin)

        def _select_by_id(table, target_id: int) -> None:
            for row in range(table.rowCount()):
                item = table.item(row, 0)
                if item is not None and item.data(Qt.UserRole) == target_id:
                    table.selectRow(row)
                    return
            raise AssertionError(f"Row id={target_id} not found in table")

        # Counter Sale UI
        cs_page = CounterSalePage()
        try:
            cs_page._hist_date.setDate(QDate.fromString(self.filed_date, "yyyy-MM-dd"))
            cs_page._refresh_history()
            _select_by_id(cs_page._hist_table, sale_id)
            self._dialogs.clear()
            self.assertIsNone(cs_page._on_edit())
            self.assertTrue(any(t == "GST Period Locked" for t, _ in self._dialogs))
            self._dialogs.clear()
            cs_page._on_delete()
            self.assertTrue(any(t == "GST Period Locked" for t, _ in self._dialogs))
            self.assertIsNotNone(SalesDAO.get_by_id(sale_id))
        finally:
            cs_page.close()

        # Purchase UI
        pur_page = PurchaseInvoicePage()
        try:
            pur_page._refresh_history()
            _select_by_id(pur_page._hist_table, pur_id)
            self._dialogs.clear()
            pur_page._on_edit()
            self.assertTrue(any(t == "GST Period Locked" for t, _ in self._dialogs))
            self._dialogs.clear()
            pur_page._on_delete()
            self.assertTrue(any(t == "GST Period Locked" for t, _ in self._dialogs))
            self.assertIsNotNone(PurchaseDAO.get_by_id(pur_id))
        finally:
            pur_page.close()

        # Credit Note UI
        cn_page = CreditNotePage()
        try:
            cn_page._refresh_history()
            _select_by_id(cn_page._hist_table, cn_id)
            self._dialogs.clear()
            cn_page._on_edit()
            self.assertTrue(any(t == "GST Period Locked" for t, _ in self._dialogs))
            self._dialogs.clear()
            cn_page._on_delete()
            self.assertTrue(any(t == "GST Period Locked" for t, _ in self._dialogs))
            self.assertIsNotNone(CreditNoteDAO.get_by_id(cn_id))
        finally:
            cn_page.close()

        # Debit Note UI
        dn_page = DebitNotePage()
        try:
            dn_page._refresh_history()
            _select_by_id(dn_page._hist_table, dn_id)
            self._dialogs.clear()
            dn_page._on_edit()
            self.assertTrue(any(t == "GST Period Locked" for t, _ in self._dialogs))
            self._dialogs.clear()
            dn_page._on_delete()
            self.assertTrue(any(t == "GST Period Locked" for t, _ in self._dialogs))
            self.assertIsNotNone(DebitNoteDAO.get_by_id(dn_id))
        finally:
            dn_page.close()


if __name__ == "__main__":
    unittest.main()
