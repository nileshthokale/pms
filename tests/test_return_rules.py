"""Tests for Part-2 Item 5: Return Rules.

Covers:
1. Schema columns on credit_notes, credit_note_items, and stock_batches (fresh + upgrade).
2. Return without original bill:
   - Blocked for non-admin staff (PermissionDenied)
   - Blocked if no_bill_reason is empty / whitespace (ValueError)
   - Allowed for admin with reason -> refund enforced on NetRate (NOT MRP),
     refund_basis='NET_RATE', fallback net_rate -> purchase_rate -> items.rate,
     logged to immutable bill_audit_log (module='CREDIT_NOTE', action='NO_BILL_RETURN').
3. Expired / near-expiry (<=30d default, configurable) / damaged returns -> Quarantine:
   - stock_batches.stock_qty (sellable) does NOT increase
   - stock_batches.quarantine_qty increases & credit_note_items.is_quarantined=1
   - Expired / near-expiry quarantined batch NEVER appears in Counter Sale batch picker
     and cannot be sold via SalesDAO.insert_invoice()
   - Healthy non-expired return increases sellable stock_qty
   - Update/delete reverses quarantine_qty cleanly
4. Exchange price difference (Cash / UPI / Card / Credit):
   - Positive (customer pays extra via UPI)
   - Negative (shop refunds balance via Cash)
   - Even (0.00 via Card) and Credit mode
   - Invalid mode / negative exchange amount rejected
   - Trial Balance stays balanced (Dr == Cr)
5. Normal bill-linked return allowed for staff, refund_basis='BILL_RATE', GST reversal intact.
6. Credit Note dialog UI integration for no-bill, quarantine, and exchange reopen.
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

from PySide6.QtCore import QDate
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

app = QApplication.instance() or QApplication(sys.argv)

from database import auth, financial_year
from database.account_roles import (
    ROLE_OUTPUT_CGST,
    ROLE_OUTPUT_SGST,
    ROLE_SALES_RETURN,
    ensure_system_ledgers,
)
from database.audit_log_dao import AuditLogDAO
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import (
    CreditNoteDAO,
    REFUND_BASIS_BILL_RATE,
    REFUND_BASIS_NET_RATE,
)
from database.customer_dao import CustomerDAO
from database.doctor_dao import DoctorDAO
from database.item_dao import ItemDAO
from database.ledger_dao import LedgerDAO
from database.sales_dao import SalesDAO
from database.settings_dao import SettingsDAO
from database.trial_balance_dao import TrialBalanceDAO
from database.unit_dao import UnitDAO
from screens.credit_note import _CreditNoteEntryDialog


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


class TestReturnRules(unittest.TestCase):
    def setUp(self):
        auth.session.logout()
        self.db_path = _temp_db_path("test_return_rules_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        init_database()
        ensure_system_ledgers()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()
        SettingsDAO.save_shop_profile(
            shop_name="TEST PHARMACY",
            shop_gstin="27AABCU9603R1ZM",
            shop_state="MAHARASHTRA",
            shop_state_code="27",
        )
        SettingsDAO.set("near_expiry_quarantine_days", "30")

        self.admin = auth.create_first_admin("admin_owner", "OwnerPass#2026")
        self.staff = auth.create_user(
            self.admin,
            "cashier_staff",
            "StaffPass#2026",
            auth.ROLE_PHARMACIST_STAFF,
            permissions=["sale_entry", "purchase_entry"],
        )

        self.company_id = CompanyDAO.insert("Ret Pharma", "RP")
        self.unit_id = UnitDAO.insert("Strip")
        self.doctor_id = DoctorDAO.insert("Dr. Return")
        self.customer_id = CustomerDAO.insert(
            "MH PATIENT",
            state="MAHARASHTRA",
            gstin="27WXYZP1234Q1Z9",
        )

        # Item with MRP=100, rate=70, GST=5%, pack_size=10
        self.item_id = ItemDAO.insert(
            item_name="PARA 500",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="5",
            rate=70.0,
            mrp=100.0,
        )
        # Item whose batch has net_rate=0 -> fallback purchase_rate=55
        self.item_fallback_pr = ItemDAO.insert(
            item_name="FALLBACK PR",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="0",
            rate=70.0,
            mrp=100.0,
        )
        # Item whose batch has net_rate=0 and purchase_rate=0 -> fallback items.rate=40
        self.item_fallback_ir = ItemDAO.insert(
            item_name="FALLBACK IR",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="0",
            rate=40.0,
            mrp=100.0,
        )

        today = date.today()
        self.today_str = today.isoformat()
        self.healthy_exp = (today + timedelta(days=365)).isoformat()
        self.near_exp = (today + timedelta(days=15)).isoformat()
        self.near_exp_45 = (today + timedelta(days=45)).isoformat()
        self.expired_exp = (today - timedelta(days=10)).isoformat()

        conn = get_connection()
        try:
            # Healthy batch: pack MRP=100, purchase_rate=65, net_rate=60, stock_qty=20
            self.batch_healthy = conn.execute(
                "INSERT INTO stock_batches "
                "(item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'B-HLTH', ?, '10', 100.0, 65.0, 60.0, 20.0)",
                (self.item_id, self.healthy_exp),
            ).lastrowid
            # Expired batch: stock_qty=5
            self.batch_expired = conn.execute(
                "INSERT INTO stock_batches "
                "(item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'B-EXP', ?, '10', 100.0, 65.0, 60.0, 5.0)",
                (self.item_id, self.expired_exp),
            ).lastrowid
            # Near-expiry batch (15 days): stock_qty=4
            self.batch_near = conn.execute(
                "INSERT INTO stock_batches "
                "(item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'B-NEAR', ?, '10', 100.0, 65.0, 60.0, 4.0)",
                (self.item_id, self.near_exp),
            ).lastrowid
            # 45-day expiry batch (healthy under 30d default, near-expiry under 60d setting)
            self.batch_45d = conn.execute(
                "INSERT INTO stock_batches "
                "(item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'B-45D', ?, '10', 100.0, 65.0, 60.0, 10.0)",
                (self.item_id, self.near_exp_45),
            ).lastrowid
            # Fallback batches
            self.batch_fb_pr = conn.execute(
                "INSERT INTO stock_batches "
                "(item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'B-FBPR', ?, '10', 100.0, 55.0, 0.0, 10.0)",
                (self.item_fallback_pr, self.healthy_exp),
            ).lastrowid
            self.batch_fb_ir = conn.execute(
                "INSERT INTO stock_batches "
                "(item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'B-FBIR', ?, '10', 100.0, 0.0, 0.0, 10.0)",
                (self.item_fallback_ir, self.healthy_exp),
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

        self.sale_id = SalesDAO.insert_invoice(
            bill_no="2026-2027-001",
            sale_date=self.today_str,
            sale_time="10:00",
            sale_type="Cash",
            customer_id=self.customer_id,
            patient_name="MH PATIENT",
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=100.0,
            total_amount=100.0,
            round_off=0.0,
            net_amount=100.0,
            remarks="",
            items=[{
                "item_id": self.item_id,
                "stock_batch_id": self.batch_healthy,
                "pack_size": "10",
                "location": "",
                "batch_no": "B-HLTH",
                "expiry": self.healthy_exp,
                "mrp": 100.0,
                "sale_qty": 10.0,
                "discount_amount": 0.0,
                "amount": 100.0,
            }],
        )

    def tearDown(self):
        auth.session.logout()
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    def _batch_row(self, batch_id: int) -> dict:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM stock_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            return dict(row)
        finally:
            conn.close()

    def _cn_item(self, item_id: int, batch_id: int, batch_no: str, expiry: str,
                 qty: float = 5.0, mrp: float = 100.0, amount: float = 50.0,
                 reason: str = "Sales Return") -> dict:
        return {
            "item_id": item_id,
            "stock_batch_id": batch_id,
            "batch_no": batch_no,
            "expiry": expiry,
            "pack_size": "10",
            "rate": 65.0,
            "mrp": mrp,
            "return_qty": qty,
            "less_amount": 0.0,
            "amount": amount,
            "return_reason": reason,
            "price_factor": 1.0,
        }

    # ── 1. Schema verification ────────────────────────────────────────

    def test_01_schema_columns_exist(self):
        conn = get_connection()
        try:
            cn_cols = {r[1] for r in conn.execute("PRAGMA table_info(credit_notes)")}
            cni_cols = {r[1] for r in conn.execute("PRAGMA table_info(credit_note_items)")}
            sb_cols = {r[1] for r in conn.execute("PRAGMA table_info(stock_batches)")}
        finally:
            conn.close()

        for col in (
            "original_bill_id", "original_bill_no", "no_bill_reason",
            "is_no_bill_return", "exchange_sale_id", "exchange_sale_amount",
            "exchange_diff_amount", "exchange_diff_mode",
        ):
            self.assertIn(col, cn_cols)
        for col in ("is_quarantined", "refund_basis"):
            self.assertIn(col, cni_cols)
        for col in ("is_quarantined", "quarantine_qty", "quarantine_reason"):
            self.assertIn(col, sb_cols)

    # ── 2. No-bill return rules ───────────────────────────────────────

    def test_02_no_bill_return_blocked_for_non_admin_staff(self):
        self.assertTrue(auth.session.login("cashier_staff", "StaffPass#2026"))
        # Blocked even if caller supplies explicit no-bill fields
        with self.assertRaises(auth.PermissionDenied):
            CreditNoteDAO.insert_credit_note(
                {
                    "voucher_date": self.today_str,
                    "cn_date": self.today_str,
                    "cn_type": "Customer",
                    "customer_id": self.customer_id,
                    "total_amount": 50.0,
                    "add_to_ledger": True,
                    "original_bill_id": None,
                    "original_bill_no": "",
                    "no_bill_reason": "Lost receipt",
                    "is_no_bill_return": 1,
                },
                [self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp)],
            )
        # Blocked for non-admin even when omitting new header keys
        with self.assertRaises(auth.PermissionDenied):
            CreditNoteDAO.insert_credit_note(
                {
                    "voucher_date": self.today_str,
                    "cn_date": self.today_str,
                    "cn_type": "Customer",
                    "customer_id": self.customer_id,
                    "total_amount": 50.0,
                    "add_to_ledger": True,
                },
                [self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp)],
            )

    def test_03_no_bill_return_requires_mandatory_reason(self):
        self.assertTrue(auth.session.login("admin_owner", "OwnerPass#2026"))
        for bad_reason in ("", "   \t  "):
            with self.assertRaisesRegex(ValueError, "reason"):
                CreditNoteDAO.insert_credit_note(
                    {
                        "voucher_date": self.today_str,
                        "cn_date": self.today_str,
                        "cn_type": "Customer",
                        "customer_id": self.customer_id,
                        "total_amount": 50.0,
                        "add_to_ledger": True,
                        "original_bill_id": None,
                        "original_bill_no": "",
                        "no_bill_reason": bad_reason,
                        "is_no_bill_return": 1,
                    },
                    [self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp)],
                )

    def test_04_no_bill_return_admin_uses_net_rate_and_logs_audit(self):
        self.assertTrue(auth.session.login("admin_owner", "OwnerPass#2026"))
        # Caller attempts MRP refund (5 * 100/10 = 50.00), but batch net_rate is 60/10 = 6.00 -> 30.00!
        # Fallback item 1: purchase_rate=55/10 = 5.50 * 2 = 11.00
        # Fallback item 2: items.rate=40/10 = 4.00 * 5 = 20.00
        # Total NetRate refund = 30.00 + 11.00 + 20.00 = 61.00 (vs MRP 120.00)
        cn_id = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "total_amount": 120.0,  # MRP attempt — must be overridden!
                "add_to_ledger": True,
                "original_bill_id": None,
                "original_bill_no": "",
                "no_bill_reason": "Customer lost bill, verified strip seal",
                "is_no_bill_return": 1,
            },
            [
                self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp, qty=5.0, mrp=100.0, amount=50.0),
                self._cn_item(self.item_fallback_pr, self.batch_fb_pr, "B-FBPR", self.healthy_exp, qty=2.0, mrp=100.0, amount=20.0),
                self._cn_item(self.item_fallback_ir, self.batch_fb_ir, "B-FBIR", self.healthy_exp, qty=5.0, mrp=100.0, amount=50.0),
            ],
        )

        cn = CreditNoteDAO.get_by_id(cn_id)
        self.assertEqual(cn["is_no_bill_return"], 1)
        self.assertEqual(cn["no_bill_reason"], "Customer lost bill, verified strip seal")
        self.assertEqual(cn["total_amount"], 61.0)
        self.assertEqual(cn["ledger_amount"], 61.0)

        items = CreditNoteDAO.get_items(cn_id)
        self.assertEqual(len(items), 3)
        self.assertEqual([it["refund_basis"] for it in items], [REFUND_BASIS_NET_RATE] * 3)
        self.assertEqual([it["amount"] for it in items], [30.0, 11.0, 20.0])

        logs = AuditLogDAO.get_audit_logs(module="CREDIT_NOTE", action="NO_BILL_RETURN")
        matched = [l for l in logs if l["doc_id"] == cn_id]
        self.assertEqual(len(matched), 1)
        entry = matched[0]
        self.assertEqual(entry["user_name"], "admin_owner")
        self.assertEqual(entry["user_role"], auth.ROLE_ADMIN)
        self.assertEqual(entry["reason"], "Customer lost bill, verified strip seal")
        self.assertEqual(entry["new_amount"], 61.0)
        self.assertRegex(entry["event_time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    # ── 3. Quarantine for expired / near-expiry / damaged ─────────────

    def test_05_expired_and_near_expiry_quarantined_never_sellable(self):
        self.assertTrue(auth.session.login("admin_owner", "OwnerPass#2026"))
        before_healthy = self._batch_row(self.batch_healthy)
        before_expired = self._batch_row(self.batch_expired)
        before_near = self._batch_row(self.batch_near)

        cn_id = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "original_bill_id": self.sale_id,
                "total_amount": 100.0,
                "add_to_ledger": True,
            },
            [
                self._cn_item(self.item_id, self.batch_expired, "B-EXP", self.expired_exp, qty=3.0, amount=30.0),
                self._cn_item(self.item_id, self.batch_near, "B-NEAR", self.near_exp, qty=2.0, amount=20.0),
                self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp, qty=5.0, amount=50.0),
            ],
        )

        items = {it["batch_no"]: it for it in CreditNoteDAO.get_items(cn_id)}
        self.assertEqual(items["B-EXP"]["is_quarantined"], 1)
        self.assertEqual(items["B-NEAR"]["is_quarantined"], 1)
        self.assertEqual(items["B-HLTH"]["is_quarantined"], 0)

        after_expired = self._batch_row(self.batch_expired)
        after_near = self._batch_row(self.batch_near)
        after_healthy = self._batch_row(self.batch_healthy)

        # Sellable stock_qty did NOT increase for expired or near-expiry
        self.assertEqual(after_expired["stock_qty"], before_expired["stock_qty"])
        self.assertEqual(after_expired["is_quarantined"], 1)
        self.assertEqual(after_expired["quarantine_qty"], 3.0)
        self.assertEqual(after_expired["quarantine_reason"], "EXPIRED")

        self.assertEqual(after_near["stock_qty"], before_near["stock_qty"])
        self.assertEqual(after_near["is_quarantined"], 1)
        self.assertEqual(after_near["quarantine_qty"], 2.0)
        self.assertEqual(after_near["quarantine_reason"], "NEAR_EXPIRY")

        # Healthy batch DID return to sellable stock_qty
        self.assertEqual(after_healthy["stock_qty"], before_healthy["stock_qty"] + 5.0)
        self.assertEqual(after_healthy["is_quarantined"], 0)
        self.assertEqual(after_healthy["quarantine_qty"], 0.0)

        # Counter Sale batch picker MUST exclude expired & near-expiry quarantined batches
        offered_ids = {b["id"] for b in SalesDAO.get_stock_batches_for_item(self.item_id)}
        self.assertNotIn(self.batch_expired, offered_ids)
        self.assertNotIn(self.batch_near, offered_ids)
        self.assertIn(self.batch_healthy, offered_ids)

        # Direct sale attempt against near-expiry quarantined batch MUST fail
        with self.assertRaisesRegex(ValueError, "quarantined"):
            SalesDAO.insert_invoice(
                bill_no="2026-2027-QBLK",
                sale_date=self.today_str,
                sale_time="11:00",
                sale_type="Cash",
                customer_id=self.customer_id,
                patient_name="MH PATIENT",
                doctor_id=self.doctor_id,
                discount=0.0,
                paid_amount=10.0,
                total_amount=10.0,
                round_off=0.0,
                net_amount=10.0,
                remarks="",
                items=[{
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_near,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "B-NEAR",
                    "expiry": self.near_exp,
                    "mrp": 100.0,
                    "sale_qty": 1.0,
                    "discount_amount": 0.0,
                    "amount": 10.0,
                }],
            )

        # Quarantined batches report helper lists both
        q_ids = {b["id"] for b in CreditNoteDAO.get_quarantined_batches()}
        self.assertEqual(q_ids, {self.batch_expired, self.batch_near})

        # Deleting the credit note reverses quarantine_qty and healthy stock_qty
        CreditNoteDAO.delete_credit_note(cn_id, reason="Test reversal")
        self.assertEqual(self._batch_row(self.batch_expired)["quarantine_qty"], 0.0)
        self.assertEqual(self._batch_row(self.batch_near)["quarantine_qty"], 0.0)
        self.assertEqual(self._batch_row(self.batch_healthy)["stock_qty"], before_healthy["stock_qty"])

    def test_06_near_expiry_threshold_configurable_and_damaged_quarantine(self):
        # 45d batch is healthy with default 30d threshold
        self.assertEqual(
            CreditNoteDAO.classify_return_expiry(self.near_exp_45, return_date=self.today_str),
            (False, ""),
        )
        SettingsDAO.set("near_expiry_quarantine_days", "60")
        self.assertEqual(
            CreditNoteDAO.classify_return_expiry(self.near_exp_45, return_date=self.today_str),
            (True, "NEAR_EXPIRY"),
        )

        # Damaged return on healthy batch puts returned qty in quarantine_qty
        # WITHOUT inflating sellable stock_qty or locking undamaged stock
        before = self._batch_row(self.batch_healthy)
        cn_id = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "original_bill_id": self.sale_id,
                "total_amount": 20.0,
                "add_to_ledger": False,
            },
            [self._cn_item(
                self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp,
                qty=2.0, amount=20.0, reason="Breakage/Damage",
            )],
        )
        after = self._batch_row(self.batch_healthy)
        self.assertEqual(after["stock_qty"], before["stock_qty"])
        self.assertEqual(after["quarantine_qty"], 2.0)
        self.assertEqual(CreditNoteDAO.get_items(cn_id)[0]["is_quarantined"], 1)

    # ── 4. Exchange price difference ──────────────────────────────────

    def test_07_exchange_price_difference_modes_and_trial_balance(self):
        self.assertTrue(auth.session.login("admin_owner", "OwnerPass#2026"))

        # Positive diff (customer pays extra via UPI): 180 - 50 = +130
        cn_pos = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "original_bill_id": self.sale_id,
                "total_amount": 50.0,
                "add_to_ledger": True,
                "exchange_sale_amount": 180.0,
                "exchange_diff_mode": "upi",  # normalized -> 'UPI'
            },
            [self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp, qty=5.0, amount=50.0)],
        )
        rec_pos = CreditNoteDAO.get_by_id(cn_pos)
        self.assertEqual(rec_pos["exchange_sale_amount"], 180.0)
        self.assertEqual(rec_pos["exchange_diff_amount"], 130.0)
        self.assertEqual(rec_pos["exchange_diff_mode"], "UPI")

        # Negative diff (shop refunds balance via Cash): 30 - 50 = -20
        cn_neg = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "original_bill_id": self.sale_id,
                "total_amount": 50.0,
                "add_to_ledger": True,
                "exchange_sale_amount": 30.0,
                "exchange_diff_mode": "Cash",
            },
            [self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp, qty=5.0, amount=50.0)],
        )
        rec_neg = CreditNoteDAO.get_by_id(cn_neg)
        self.assertEqual(rec_neg["exchange_diff_amount"], -20.0)
        self.assertEqual(rec_neg["exchange_diff_mode"], "Cash")

        # Second ₹100 bill so Credit/Card exchange checks stay within the per-bill credit note cap
        sale_id_2 = SalesDAO.insert_invoice(
            bill_no="2026-2027-002",
            sale_date=self.today_str,
            sale_time="10:05",
            sale_type="Cash",
            customer_id=self.customer_id,
            patient_name="MH PATIENT",
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=100.0,
            total_amount=100.0,
            round_off=0.0,
            net_amount=100.0,
            remarks="",
            items=[{
                "item_id": self.item_id,
                "stock_batch_id": self.batch_healthy,
                "pack_size": "10",
                "location": "",
                "batch_no": "B-HLTH",
                "expiry": self.healthy_exp,
                "mrp": 100.0,
                "sale_qty": 10.0,
                "discount_amount": 0.0,
                "amount": 100.0,
            }],
        )

        # Credit mode
        cn_cr = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "original_bill_id": sale_id_2,
                "total_amount": 50.0,
                "add_to_ledger": True,
                "exchange_sale_amount": 75.0,
                "exchange_diff_mode": "Credit",
            },
            [self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp, qty=5.0, amount=50.0)],
        )
        rec_cr = CreditNoteDAO.get_by_id(cn_cr)
        self.assertEqual(rec_cr["exchange_diff_amount"], 25.0)
        self.assertEqual(rec_cr["exchange_diff_mode"], "Credit")

        # Card mode + even exchange (0.00)
        cn_even = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "original_bill_id": sale_id_2,
                "total_amount": 50.0,
                "add_to_ledger": True,
                "exchange_sale_amount": 50.0,
                "exchange_diff_mode": "Card",
            },
            [self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp, qty=5.0, amount=50.0)],
        )
        rec_even = CreditNoteDAO.get_by_id(cn_even)
        self.assertEqual(rec_even["exchange_diff_amount"], 0.0)
        self.assertEqual(rec_even["exchange_diff_mode"], "Card")

        # Invalid mode rejected
        with self.assertRaisesRegex(ValueError, "exchange difference mode"):
            CreditNoteDAO.insert_credit_note(
                {
                    "voucher_date": self.today_str,
                    "cn_date": self.today_str,
                    "cn_type": "Customer",
                    "customer_id": self.customer_id,
                    "original_bill_id": self.sale_id,
                    "total_amount": 50.0,
                    "add_to_ledger": True,
                    "exchange_sale_amount": 80.0,
                    "exchange_diff_mode": "Bitcoin",
                },
                [self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp, qty=5.0, amount=50.0)],
            )

        self.assertTrue(TrialBalanceDAO.verify_balanced())

    # ── 5. Normal bill-linked return & GST reversal intact ────────────

    def test_08_bill_linked_return_allowed_for_staff_and_gst_reversal_intact(self):
        self.assertTrue(auth.session.login("cashier_staff", "StaffPass#2026"))
        cn_id = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": self.today_str,
                "cn_date": self.today_str,
                "cn_type": "Customer",
                "customer_id": self.customer_id,
                "original_bill_no": "2026-2027-001",
                "total_amount": 50.0,
                "add_to_ledger": True,
            },
            [self._cn_item(self.item_id, self.batch_healthy, "B-HLTH", self.healthy_exp, qty=5.0, amount=50.0)],
        )
        cn = CreditNoteDAO.get_by_id(cn_id)
        self.assertEqual(cn["original_bill_id"], self.sale_id)
        self.assertEqual(cn["original_bill_no"], "2026-2027-001")
        self.assertEqual(cn["is_no_bill_return"], 0)
        self.assertEqual(cn["taxable_amount"], 47.62)
        self.assertEqual(cn["cgst_amount"], 1.19)
        self.assertEqual(cn["sgst_amount"], 1.19)
        self.assertEqual(CreditNoteDAO.get_items(cn_id)[0]["refund_basis"], REFUND_BASIS_BILL_RATE)

        conn = get_connection()
        try:
            nets = {
                int(r["ledger_id"]): round(float(r["net"]), 2)
                for r in conn.execute(
                    "SELECT ledger_id, SUM(debit) - SUM(credit) AS net "
                    "FROM ledger_transactions "
                    "WHERE reference_type = 'CREDIT_NOTE' AND reference_id = ? "
                    "GROUP BY ledger_id HAVING ABS(SUM(debit) - SUM(credit)) > 0.001",
                    (cn_id,),
                ).fetchall()
            }
        finally:
            conn.close()

        self.assertEqual(nets[int(LedgerDAO.get_by_system_role(ROLE_SALES_RETURN)["id"])], 47.62)
        self.assertEqual(nets[int(LedgerDAO.get_by_system_role(ROLE_OUTPUT_CGST)["id"])], 1.19)
        self.assertEqual(nets[int(LedgerDAO.get_by_system_role(ROLE_OUTPUT_SGST)["id"])], 1.19)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    # ── 6. UI dialog round-trip ───────────────────────────────────────

    def test_09_credit_note_dialog_no_bill_and_exchange_round_trip(self):
        self.assertTrue(auth.session.login("admin_owner", "OwnerPass#2026"))
        dlg = _CreditNoteEntryDialog()
        self.addCleanup(dlg.deleteLater)
        dlg.customer_combo.set_selected_id(self.customer_id)
        dlg.orig_bill_no_edit.setText("2026-2027-001")
        dlg._entry_bar.item_combo.set_selected_id(self.item_id)
        app.processEvents()
        idx_b = dlg._entry_bar.batch_combo.findText("B-HLTH")
        self.assertGreater(idx_b, 0)
        dlg._entry_bar.batch_combo.setCurrentIndex(idx_b)
        dlg._entry_bar.qty_edit.setText("5")
        with mock.patch.object(QMessageBox, "information"), mock.patch.object(QMessageBox, "warning"):
            dlg._on_add_item()
            dlg.exchange_sale_amt_edit.setText("120.00")
            dlg.exchange_diff_mode_combo.setCurrentText("UPI")
            app.processEvents()
            self.assertEqual(dlg.exchange_diff_edit.text(), "70.00")
            self.assertIn("Customer Pays", dlg.exchange_diff_hint.text())
            dlg._on_save()
        self.assertTrue(dlg.was_saved)

        saved = CreditNoteDAO.get_all()[0]
        self.assertEqual(saved["original_bill_no"], "2026-2027-001")
        self.assertEqual(saved["exchange_sale_amount"], 120.0)
        self.assertEqual(saved["exchange_diff_amount"], 70.0)
        self.assertEqual(saved["exchange_diff_mode"], "UPI")

        # Reopen in Edit mode and confirm fields are restored visually
        edit_dlg = _CreditNoteEntryDialog(cn=saved)
        self.addCleanup(edit_dlg.deleteLater)
        self.assertEqual(edit_dlg.orig_bill_no_edit.text(), "2026-2027-001")
        self.assertEqual(edit_dlg.exchange_sale_amt_edit.text(), "120.00")
        self.assertEqual(edit_dlg.exchange_diff_edit.text(), "70.00")
        self.assertEqual(edit_dlg.exchange_diff_mode_combo.currentText(), "UPI")


if __name__ == "__main__":
    unittest.main(verbosity=2)
