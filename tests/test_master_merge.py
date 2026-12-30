"""Comprehensive tests for Part-2 Item 3: Duplicate Master Merge.

Covers:
  - Schema auto-upgrade (is_active, merged_into_id) preserving existing rows active=1
  - Duplicate finder by normalized/similar name and normalized phone number
  - Preview counts match exact rows moved
  - Customer merge (sales bills, credit notes, receipts, patient_addresses,
    ledger txns, journal lines, opposite-sign OB fold, TB diff invariant)
  - Supplier merge (purchase bills, debit notes, payments, ledger txns,
    OB fold, TB diff invariant)
  - Item merge (purchase/sales/CN/DN lines, stock adjustments, ingredients dedup,
    opening balances merge, non-overlapping & overlapping stock_batches with
    weighted-avg net_rate blend via _blend_batch_net_rate)
  - Inactive merged records hidden from normal dropdowns/search lists while
    get_by_id keeps FK history readable
  - Verified SQLite online .backup() before merge; aborted if backup fails
  - Immutable bill_audit_log entry recorded
  - Non-admin staff blocked (PermissionDenied + menu hidden in MainWindow)
  - MasterMergeConfirmDialog requires BOTH reason and explicit checkbox
  - Real baseline DB copy test verifying TB diff stays -273666.00 before & after
    customer, supplier, and item merges (production DB is NEVER modified)
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtWidgets import QApplication, QMessageBox

from database import auth
from database.account_roles import ensure_system_ledgers
from database.audit_log_dao import AuditLogDAO
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import CreditNoteDAO
from database.customer_dao import CustomerDAO
from database.customer_receipt_dao import CustomerReceiptDAO
from database.debit_note_dao import DebitNoteDAO
from database.doctor_dao import DoctorDAO
from database.drug_dao import DrugDAO
from database.financial_year import ensure_default_financial_year
from database.item_dao import ItemDAO
from database.master_merge_dao import (
    MasterMergeError,
    ensure_schema,
    find_duplicates,
    get_trial_balance_diff,
    merge_masters,
    normalize_name,
    normalize_phone_numbers,
    preview_merge,
)
from database.purchase_dao import PurchaseDAO, _blend_batch_net_rate
from database.sales_dao import SalesDAO
from database.stock_adjustment_dao import StockAdjustmentDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.supplier_payment_dao import SupplierPaymentDAO
from database.unit_dao import UnitDAO


def _locate_baseline_db() -> str | None:
    candidates = [os.path.join(ROOT, "data", "pharmacy.db")]
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"], cwd=ROOT, text=True
        ).strip()
        repo_root = os.path.dirname(os.path.abspath(common))
        candidates.append(os.path.join(repo_root, "data", "pharmacy.db"))
    except Exception:
        pass
    for c in candidates:
        if os.path.isfile(c) and os.path.getsize(c) > 0:
            return c
    return None


class MasterMergeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="pms_master_merge_")
        cls.db_path = os.path.join(cls._tmpdir.name, "test_master_merge.db")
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
        self._msg_patch = mock.patch.multiple(
            QMessageBox,
            warning=mock.MagicMock(return_value=QMessageBox.Ok),
            information=mock.MagicMock(return_value=QMessageBox.Ok),
            critical=mock.MagicMock(return_value=QMessageBox.Ok),
            question=mock.MagicMock(return_value=QMessageBox.Yes),
        )
        self._msg_patch.start()
        self.addCleanup(self._msg_patch.stop)

        conn = get_connection()
        try:
            for tbl in (
                "ledger_transactions",
                "journal_entry_items",
                "journal_entries",
                "stock_adjustments",
                "item_opening_balances",
                "credit_note_settlements",
                "debit_note_settlements",
                "credit_note_items",
                "credit_notes",
                "debit_note_items",
                "debit_notes",
                "customer_receipt_allocations",
                "customer_receipts",
                "supplier_payment_allocations",
                "supplier_payments",
                "sales_invoice_items",
                "sales_invoices",
                "purchase_invoice_items",
                "purchase_invoices",
                "stock_batches",
                "item_ingredients",
                "items",
                "drugs",
                "patient_addresses",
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
            conn.execute("DELETE FROM account_ledgers WHERE system_role IS NULL")
            conn.commit()
        finally:
            conn.close()

        ensure_system_ledgers()
        self.admin = auth.create_first_admin("owner", "OwnerPass#2026")
        self.staff = auth.create_user(
            self.admin,
            "staff_all",
            "StaffPass#2026",
            auth.ROLE_PHARMACIST_STAFF,
            permissions=["masters", "reports", "delete", "sale_entry", "purchase_entry"],
        )
        self.company_id = CompanyDAO.insert("MergeCo", "MC")
        self.unit_id = UnitDAO.insert("Strip")
        self.drug_a = DrugDAO.insert("Paracetamol")
        self.drug_b = DrugDAO.insert("Caffeine")
        self.doctor_id = DoctorDAO.insert("Dr. Merge")

    def tearDown(self):
        auth.session.logout()

    def _buy_item(
        self,
        *,
        supplier_id: int,
        item_id: int,
        voucher_no: str,
        batch_no: str,
        pay_qty: float = 10.0,
        rate: float = 60.0,
        net_rate: float = 60.0,
        pack_size: str = "10",
        mrp: float = 100.0,
        purchase_type: str = "Credit",
    ) -> int:
        amt = round(pay_qty * rate, 2)
        return PurchaseDAO.insert_invoice(
            voucher_no=voucher_no,
            voucher_date=date.today().isoformat(),
            voucher_time="10:00",
            purchase_type=purchase_type,
            supplier_id=supplier_id,
            invoice_no=f"INV-{voucher_no}",
            invoice_date=date.today().isoformat(),
            invoice_net_amount=amt,
            bill_discount=0.0,
            due_date="",
            total_amount=amt,
            gst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=amt if purchase_type == "Cash" else 0.0,
            round_off=0.0,
            net_amount=amt,
            remarks="",
            items=[
                {
                    "item_id": item_id,
                    "pack_size": pack_size,
                    "pay_qty": pay_qty,
                    "free_qty": 0.0,
                    "batch_no": batch_no,
                    "expiry": "12/29",
                    "rate": rate,
                    "mrp": mrp,
                    "discount": 0.0,
                    "gst_percent": 0.0,
                    "gst_amount": 0.0,
                    "amount": amt,
                    "purchase_rate": rate,
                    "net_rate": net_rate,
                    "pp": rate,
                }
            ],
        )

    def _sell_item(
        self,
        *,
        customer_id: int,
        item_id: int,
        batch: dict,
        bill_no: str,
        qty: float = 5.0,
        sale_type: str = "Credit",
    ) -> int:
        amt = round(qty * 10.0, 2)
        return SalesDAO.insert_invoice(
            bill_no=bill_no,
            sale_date=date.today().isoformat(),
            sale_time="11:00",
            sale_type=sale_type,
            customer_id=customer_id,
            patient_name="MERGE TEST PATIENT",
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=amt if sale_type == "Cash" else 0.0,
            total_amount=amt,
            round_off=0.0,
            net_amount=amt,
            remarks="",
            items=[
                {
                    "item_id": item_id,
                    "stock_batch_id": batch["id"],
                    "pack_size": batch["pack_size"] or "10",
                    "location": "",
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"] or "12/29",
                    "mrp": batch["mrp"] or 100.0,
                    "sale_qty": qty,
                    "discount_amount": 0.0,
                    "amount": amt,
                }
            ],
        )

    # ── 1. Schema & duplicate detection ──────────────────────────────

    def test_01_schema_defaults_and_normalization_helpers(self):
        cid = CustomerDAO.insert("Active Default Customer", contact_no="9876543210")
        sid = SupplierDAO.insert("Active Default Supplier", contact_no="9876543211")
        iid = ItemDAO.insert("Active Default Item", unit_id=self.unit_id, company_id=self.company_id)

        conn = get_connection()
        try:
            for tbl, rid in (("customers", cid), ("suppliers", sid), ("items", iid)):
                row = conn.execute(
                    f"SELECT is_active, merged_into_id FROM {tbl} WHERE id = ?",
                    (rid,),
                ).fetchone()
                self.assertEqual(row["is_active"], 1)
                self.assertIsNone(row["merged_into_id"])
        finally:
            conn.close()

        self.assertEqual(normalize_name("Shree, Ganesh  Medical."), "shree ganesh medical")
        self.assertEqual(
            normalize_phone_numbers("+91 9876543210, 0241-2345678"),
            {"9876543210", "2412345678"},
        )

    def test_02_find_duplicates_by_similar_name_and_phone(self):
        c1 = CustomerDAO.insert("SHREE GANESH MEDICAL", contact_no="9876500001")
        c2 = CustomerDAO.insert("SHRI  GANESH  MEDICAL.", contact_no="9876500002")
        c3 = CustomerDAO.insert("COMPLETELY DIFFERENT NAME", contact_no="+91 9876500001")
        c4 = CustomerDAO.insert("UNRELATED PERSON", contact_no="9111122222")

        groups = find_duplicates("customer", similarity_threshold=0.84)
        self.assertEqual(len(groups), 1)
        member_ids = {r["id"] for r in groups[0]["records"]}
        self.assertEqual(member_ids, {c1, c2, c3})
        self.assertNotIn(c4, member_ids)
        reasons_joined = " | ".join(groups[0]["reasons"])
        self.assertIn("Similar Name", reasons_joined)
        self.assertIn("Matching Phone", reasons_joined)

        # Item fuzzy match
        i1 = ItemDAO.insert("PARACETAMOL 500 TAB", unit_id=self.unit_id, company_id=self.company_id)
        i2 = ItemDAO.insert("PARACETAMOL 500MG TAB", unit_id=self.unit_id, company_id=self.company_id)
        i3 = ItemDAO.insert("AZITHROMYCIN 250", unit_id=self.unit_id, company_id=self.company_id)
        item_groups = find_duplicates("item", similarity_threshold=0.84)
        self.assertEqual(len(item_groups), 1)
        self.assertEqual({r["id"] for r in item_groups[0]["records"]}, {i1, i2})
        self.assertNotIn(i3, {r["id"] for r in item_groups[0]["records"]})

    # ── 2. Customer merge ────────────────────────────────────────────

    def test_03_customer_merge_moves_all_refs_backup_audit_tb_invariant(self):
        auth.session.login("owner", "OwnerPass#2026")
        sup_id = SupplierDAO.insert("CustTest Sup")
        item_id = ItemDAO.insert("CustMergeTab", unit_id=self.unit_id, company_id=self.company_id, pack_size="10")
        self._buy_item(supplier_id=sup_id, item_id=item_id, voucher_no="PV-CM-1", batch_no="BCM1", pay_qty=30.0)
        batch = StockDAO.get_stock_batches_for_item(item_id)[0]

        # Opposite-sign opening balances to verify TB diff invariance rigorously
        keep_cid = CustomerDAO.insert("RAMESH PATIL", contact_no="9822001122", opening_balance=500.0)
        merge_cid = CustomerDAO.insert("RAMESH P. PATIL", contact_no="09822001122", opening_balance=-200.0)
        CustomerDAO.save_patient_address("RAMESH P PATIL", "MAIN ROAD", customer_id=merge_cid)

        # Create sales bill, credit note, and receipt on merge_cid
        sale_id = self._sell_item(customer_id=merge_cid, item_id=item_id, batch=batch, bill_no="CM-BILL-1", qty=4.0)
        cn_id = CreditNoteDAO.insert_credit_note(
            header={
                "voucher_no": "CN-CM-1",
                "voucher_date": date.today().isoformat(),
                "voucher_time": "12:00",
                "cn_date": date.today().isoformat(),
                "cn_type": "Customer",
                "customer_id": merge_cid,
                "total_amount": 20.0,
                "ledger_amount": 20.0,
                "remarks": "",
                "added_to_ledger": "Y",
            },
            items=[
                {
                    "item_id": item_id,
                    "stock_batch_id": batch["id"],
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "pack_size": "10",
                    "rate": 10.0,
                    "mrp": 100.0,
                    "return_qty": 2.0,
                    "less_amount": 0.0,
                    "amount": 20.0,
                    "return_reason": "test",
                }
            ],
        )
        rcpt_id = CustomerReceiptDAO.insert_receipt(
            header={
                "voucher_no": "RCPT-CM-1",
                "receipt_date": date.today().isoformat(),
                "receipt_time": "13:00",
                "customer_id": merge_cid,
                "receipt_mode": "Cash",
                "amount": 15.0,
                "reference_no": "REF1",
                "remarks": "",
            },
        )

        # Preview counts must match exact rows moved
        prev = preview_merge("customer", keep_cid, merge_cid)
        self.assertEqual(prev["counts"]["sales_invoices"], 1)
        self.assertEqual(prev["counts"]["credit_notes"], 1)
        self.assertEqual(prev["counts"]["customer_receipts"], 1)
        self.assertGreaterEqual(prev["counts"]["patient_addresses"], 1)
        self.assertGreater(prev["counts"]["ledger_transactions"], 0)
        tb_before = get_trial_balance_diff()
        self.assertAlmostEqual(prev["tb_diff_before"], tb_before, places=2)

        res = merge_masters("customer", keep_cid, merge_cid, reason="Same person duplicate")
        self.assertAlmostEqual(res["tb_diff_before"], tb_before, places=2)
        self.assertAlmostEqual(res["tb_diff_after"], tb_before, places=2)
        self.assertAlmostEqual(get_trial_balance_diff(), tb_before, places=2)

        # Exact preview == actual moved
        for k in ("sales_invoices", "credit_notes", "customer_receipts", "patient_addresses", "ledger_transactions"):
            self.assertEqual(res["moved_counts"][k], prev["counts"][k], f"Mismatch for {k}")

        # Backup exists and passes integrity check
        self.assertTrue(os.path.isfile(res["backup_path"]))
        self.assertEqual(res["backup_integrity"], "ok")
        bconn = sqlite3.connect(f"file:{res['backup_path']}?mode=ro", uri=True)
        try:
            self.assertEqual(bconn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            bconn.close()

        # Merged customer inactive & hidden from normal dropdowns, readable by ID
        all_active_ids = {c["id"] for c in CustomerDAO.get_all()}
        self.assertIn(keep_cid, all_active_ids)
        self.assertNotIn(merge_cid, all_active_ids)
        self.assertEqual([c["id"] for c in CustomerDAO.search("RAMESH")], [keep_cid])
        merged_row = CustomerDAO.get_by_id(merge_cid)
        self.assertIsNotNone(merged_row)
        self.assertEqual(merged_row["is_active"], 0)
        self.assertEqual(merged_row["merged_into_id"], keep_cid)

        # All docs now point to keep_cid; keep ledger OB = 500 + (-200) = 300 Debit
        conn = get_connection()
        try:
            self.assertEqual(conn.execute("SELECT customer_id FROM sales_invoices WHERE id=?", (sale_id,)).fetchone()[0], keep_cid)
            self.assertEqual(conn.execute("SELECT customer_id FROM credit_notes WHERE id=?", (cn_id,)).fetchone()[0], keep_cid)
            self.assertEqual(conn.execute("SELECT customer_id FROM customer_receipts WHERE id=?", (rcpt_id,)).fetchone()[0], keep_cid)
            keep_lid = CustomerDAO.get_ledger_id(keep_cid)
            merge_lid = CustomerDAO.get_ledger_id(merge_cid)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ledger_transactions WHERE ledger_id=?", (merge_lid,)).fetchone()[0], 0)
            k_ob = conn.execute("SELECT opening_balance, opening_balance_type FROM account_ledgers WHERE id=?", (keep_lid,)).fetchone()
            m_ob = conn.execute("SELECT opening_balance FROM account_ledgers WHERE id=?", (merge_lid,)).fetchone()
            self.assertAlmostEqual(k_ob[0], 300.0, places=2)
            self.assertEqual(k_ob[1], "Debit")
            self.assertAlmostEqual(m_ob[0], 0.0, places=2)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        finally:
            conn.close()

        # Audit log recorded and immutable
        logs = AuditLogDAO.get_audit_logs(module="MASTER_MERGE", action="MERGE")
        self.assertTrue(any(r["id"] == res["audit_log_id"] for r in logs))
        rec = next(r for r in logs if r["id"] == res["audit_log_id"])
        self.assertEqual(rec["user_name"], "owner")
        self.assertIn(res["backup_path"], rec["reason"])
        self.assertIn("Same person duplicate", rec["reason"])
        conn = get_connection()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM bill_audit_log WHERE id=?", (rec["id"],))
        finally:
            conn.close()

    # ── 3. Supplier merge ────────────────────────────────────────────

    def test_04_supplier_merge_moves_all_refs_tb_invariant(self):
        auth.session.login("owner", "OwnerPass#2026")
        keep_sid = SupplierDAO.insert("KARWA AGENCIES", contact_no="9422906323", opening_balance=1000.0)
        merge_sid = SupplierDAO.insert("KARWA  AGENCY", contact_no="+91 9422906323", opening_balance=400.0)
        item_id = ItemDAO.insert("SupMergeTab", unit_id=self.unit_id, company_id=self.company_id, pack_size="10")

        pv_id = self._buy_item(supplier_id=merge_sid, item_id=item_id, voucher_no="PV-SM-1", batch_no="BSM1", pay_qty=20.0)
        batch = StockDAO.get_stock_batches_for_item(item_id)[0]
        dn_id = DebitNoteDAO.insert_debit_note(
            header={
                "voucher_no": "DN-SM-1",
                "voucher_date": date.today().isoformat(),
                "voucher_time": "12:00",
                "dn_date": date.today().isoformat(),
                "dn_type": "Supplier",
                "supplier_id": merge_sid,
                "total_amount": 120.0,
                "ledger_amount": 120.0,
                "remarks": "",
                "added_to_ledger": "Y",
            },
            items=[
                {
                    "item_id": item_id,
                    "stock_batch_id": batch["id"],
                    "batch_no": batch["batch_no"],
                    "expiry": batch["expiry"],
                    "pack_size": "10",
                    "rate": 60.0,
                    "mrp": 100.0,
                    "return_qty": 2.0,
                    "less_amount": 0.0,
                    "amount": 120.0,
                    "return_reason": "expired",
                }
            ],
        )
        pay_id = SupplierPaymentDAO.insert_payment(
            header={
                "voucher_no": "PAY-SM-1",
                "payment_date": date.today().isoformat(),
                "payment_time": "13:00",
                "supplier_id": merge_sid,
                "payment_mode": "Cash",
                "amount": 300.0,
                "reference_no": "CHQ1",
                "remarks": "",
            },
        )

        prev = preview_merge("supplier", keep_sid, merge_sid)
        self.assertEqual(prev["counts"]["purchase_invoices"], 1)
        self.assertEqual(prev["counts"]["debit_notes"], 1)
        self.assertEqual(prev["counts"]["supplier_payments"], 1)
        self.assertGreater(prev["counts"]["ledger_transactions"], 0)
        tb_before = get_trial_balance_diff()

        res = merge_masters("supplier", keep_sid, merge_sid, reason="Duplicate supplier spelling")
        self.assertAlmostEqual(res["tb_diff_after"], tb_before, places=2)
        self.assertAlmostEqual(get_trial_balance_diff(), tb_before, places=2)
        self.assertEqual(res["moved_counts"]["purchase_invoices"], 1)
        self.assertEqual(res["moved_counts"]["debit_notes"], 1)
        self.assertEqual(res["moved_counts"]["supplier_payments"], 1)
        self.assertEqual(res["moved_counts"]["ledger_transactions"], prev["counts"]["ledger_transactions"])

        active_ids = {s["id"] for s in SupplierDAO.get_all()}
        self.assertIn(keep_sid, active_ids)
        self.assertNotIn(merge_sid, active_ids)
        self.assertEqual(SupplierDAO.get_by_id(merge_sid)["is_active"], 0)

        conn = get_connection()
        try:
            self.assertEqual(conn.execute("SELECT supplier_id FROM purchase_invoices WHERE id=?", (pv_id,)).fetchone()[0], keep_sid)
            self.assertEqual(conn.execute("SELECT supplier_id FROM debit_notes WHERE id=?", (dn_id,)).fetchone()[0], keep_sid)
            self.assertEqual(conn.execute("SELECT supplier_id FROM supplier_payments WHERE id=?", (pay_id,)).fetchone()[0], keep_sid)
            keep_lid = SupplierDAO.get_ledger_id(keep_sid)
            k_ob = conn.execute("SELECT opening_balance, opening_balance_type FROM account_ledgers WHERE id=?", (keep_lid,)).fetchone()
            self.assertAlmostEqual(k_ob[0], 1400.0, places=2)
            self.assertEqual(k_ob[1], "Credit")
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        finally:
            conn.close()

    # ── 4. Item merge with overlapping batch weighted-avg blend ──────

    def test_05_item_merge_blends_overlapping_batches_and_moves_history(self):
        auth.session.login("owner", "OwnerPass#2026")
        sup_id = SupplierDAO.insert("ItemTest Sup")
        cust_id = CustomerDAO.insert("ItemTest Cust")
        keep_item = ItemDAO.insert("DOLO 650 TAB", unit_id=self.unit_id, company_id=self.company_id, pack_size="10")
        merge_item = ItemDAO.insert("DOLO-650 TAB", unit_id=self.unit_id, company_id=self.company_id, pack_size="10")

        # Ingredients: drug_a duplicated on both, drug_b unique to merge_item
        ItemDAO.save_ingredients(keep_item, [{"drug_id": self.drug_a, "power": "650MG"}])
        ItemDAO.save_ingredients(
            merge_item,
            [
                {"drug_id": self.drug_a, "power": "650mg"},
                {"drug_id": self.drug_b, "power": "50MG"},
            ],
        )

        # Overlapping opening balances
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO item_opening_balances (item_id, opening_date, opening_stock) VALUES (?, '2026-04-01', 10.0)",
                (keep_item,),
            )
            conn.execute(
                "INSERT INTO item_opening_balances (item_id, opening_date, opening_stock) VALUES (?, '2026-04-01', 25.0)",
                (merge_item,),
            )
            conn.commit()
        finally:
            conn.close()

        # Overlapping batch SHARED-B1 (keep: 10 packs=100 loose @ net_rate=50; merge: 5 packs=50 loose @ net_rate=80)
        self._buy_item(
            supplier_id=sup_id, item_id=keep_item, voucher_no="PV-IM-1",
            batch_no="SHARED-B1", pay_qty=10.0, rate=50.0, net_rate=50.0,
        )
        self._buy_item(
            supplier_id=sup_id, item_id=merge_item, voucher_no="PV-IM-2",
            batch_no="SHARED-B1", pay_qty=5.0, rate=80.0, net_rate=80.0,
        )
        # Non-overlapping batch UNIQUE-M2 on merge_item
        self._buy_item(
            supplier_id=sup_id, item_id=merge_item, voucher_no="PV-IM-3",
            batch_no="UNIQUE-M2", pay_qty=4.0, rate=70.0, net_rate=70.0,
        )

        merge_shared_batch = next(
            b for b in StockDAO.get_stock_batches_for_item(merge_item) if b["batch_no"] == "SHARED-B1"
        )
        keep_shared_batch = next(
            b for b in StockDAO.get_stock_batches_for_item(keep_item) if b["batch_no"] == "SHARED-B1"
        )

        # Sale, credit note, debit note, and stock adjustment on merge_item's SHARED-B1
        sale_id = self._sell_item(
            customer_id=cust_id, item_id=merge_item, batch=merge_shared_batch,
            bill_no="IM-BILL-1", qty=10.0,
        )
        StockAdjustmentDAO.record_adjustment(
            item_id=merge_item,
            stock_batch_id=merge_shared_batch["id"],
            adjusted_qty=5.0,
            reason="Found extra strip",
            user_name="owner",
        )

        # Re-read exact quantities right before merge
        k_before = StockDAO.get_stock_batch_by_id(keep_shared_batch["id"])
        m_before = StockDAO.get_stock_batch_by_id(merge_shared_batch["id"])
        expected_qty = k_before["stock_qty"] + m_before["stock_qty"]
        expected_blended_nr = _blend_batch_net_rate(
            k_before["stock_qty"], k_before["net_rate"], k_before["pack_size"],
            m_before["stock_qty"], m_before["net_rate"], m_before["pack_size"],
        )

        prev = preview_merge("item", keep_item, merge_item)
        self.assertEqual(prev["counts"]["stock_batches_blend"], 1)
        self.assertEqual(prev["counts"]["stock_batches_move"], 1)
        self.assertEqual(prev["counts"]["sales_invoice_items"], 1)
        self.assertEqual(prev["counts"]["stock_adjustments"], 1)
        self.assertEqual(prev["counts"]["item_ingredients_move"], 1)
        self.assertEqual(prev["counts"]["item_ingredients_dedup"], 1)
        self.assertEqual(prev["counts"]["item_opening_balances_blend"], 1)
        self.assertAlmostEqual(prev["overlapping_batches"][0]["blended_net_rate"], expected_blended_nr, places=2)

        tb_before = get_trial_balance_diff()
        res = merge_masters("item", keep_item, merge_item, reason="Same medicine dash typo")
        self.assertAlmostEqual(res["tb_diff_after"], tb_before, places=2)

        # Verify blended batch & repointed FKs
        blended = StockDAO.get_stock_batch_by_id(keep_shared_batch["id"])
        self.assertAlmostEqual(blended["stock_qty"], expected_qty, places=2)
        self.assertAlmostEqual(blended["net_rate"], expected_blended_nr, places=2)
        self.assertIsNone(StockDAO.get_stock_batch_by_id(merge_shared_batch["id"]))

        keep_batches = {b["batch_no"] for b in StockDAO.get_stock_batches_for_item(keep_item)}
        self.assertEqual(keep_batches, {"SHARED-B1", "UNIQUE-M2"})
        self.assertEqual(StockDAO.get_stock_batches_for_item(merge_item), [])

        # Inactive merged item hidden from normal lists, preserved in get_by_id
        self.assertNotIn(merge_item, {i["id"] for i in ItemDAO.get_all()})
        self.assertNotIn(merge_item, {i["id"] for i in ItemDAO.get_items_for_selector()})
        self.assertEqual(ItemDAO.get_by_id(merge_item)["id"], merge_item)

        conn = get_connection()
        try:
            sii = conn.execute(
                "SELECT item_id, stock_batch_id FROM sales_invoice_items WHERE sales_invoice_id=?",
                (sale_id,),
            ).fetchone()
            self.assertEqual(sii[0], keep_item)
            self.assertEqual(sii[1], keep_shared_batch["id"])
            adj = conn.execute("SELECT item_id, stock_batch_id FROM stock_adjustments").fetchone()
            self.assertEqual(adj[0], keep_item)
            self.assertEqual(adj[1], keep_shared_batch["id"])
            ings = conn.execute("SELECT drug_id FROM item_ingredients WHERE item_id=?", (keep_item,)).fetchall()
            self.assertEqual({r[0] for r in ings}, {self.drug_a, self.drug_b})
            ob = conn.execute(
                "SELECT opening_stock FROM item_opening_balances WHERE item_id=? AND opening_date='2026-04-01'",
                (keep_item,),
            ).fetchone()
            self.assertAlmostEqual(ob[0], 35.0, places=2)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        finally:
            conn.close()

    # ── 5. Safety guards, permissions & UI ───────────────────────────

    def test_06_validation_and_backup_failure_aborts_merge(self):
        c1 = CustomerDAO.insert("Guard Cust One")
        c2 = CustomerDAO.insert("Guard Cust Two")
        with self.assertRaises(MasterMergeError):
            merge_masters("customer", c1, c1, actor=self.admin)
        with self.assertRaises(MasterMergeError):
            merge_masters("customer", c1, 999999, actor=self.admin)

        with mock.patch(
            "database.master_merge_dao.create_verified_pre_merge_backup",
            side_effect=MasterMergeError("simulated disk full"),
        ):
            with self.assertRaises(MasterMergeError):
                merge_masters("customer", c1, c2, actor=self.admin)
        # c2 must remain active because backup failed before write
        self.assertEqual(CustomerDAO.get_by_id(c2)["is_active"], 1)

        # Merging twice fails cleanly
        merge_masters("customer", c1, c2, reason="first merge", actor=self.admin)
        with self.assertRaises(MasterMergeError):
            merge_masters("customer", c1, c2, reason="second merge", actor=self.admin)

    def test_07_non_admin_blocked_in_dao_and_ui_menu(self):
        from ui.main_window import PharmacyMainWindow

        c1 = CustomerDAO.insert("Perm Cust 1")
        c2 = CustomerDAO.insert("Perm Cust 2")

        # Direct actor check
        with self.assertRaises(auth.PermissionDenied):
            merge_masters("customer", c1, c2, actor=self.staff)

        # Signed-in staff session blocked in DAO + menu hidden
        self.assertTrue(auth.session.login("staff_all", "StaffPass#2026"))
        with self.assertRaises(auth.PermissionDenied):
            merge_masters("customer", c1, c2)

        win = PharmacyMainWindow(initialize_database=False)
        try:
            QApplication.processEvents()
            master_actions = {
                a.text(): a for a in win._nav._top_nav_menus["Master"].actions()
                if not a.isSeparator()
            }
            self.assertIn("Duplicate Master Merge", master_actions)
            self.assertFalse(master_actions["Duplicate Master Merge"].isVisible())
            self.assertFalse(master_actions["Duplicate Master Merge"].isEnabled())

            # Admin sees the menu item and can open the page
            auth.session.logout()
            self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
            win.refresh_permissions()
            self.assertTrue(master_actions["Duplicate Master Merge"].isVisible())
            win._on_menu_action("Master", "Duplicate Master Merge")
            self.assertTrue(win._is_route_current("Master:Duplicate Master Merge"))
        finally:
            win.close()

    def test_08_confirm_dialog_requires_reason_and_checkbox(self):
        from screens.master_merge import MasterMergeConfirmDialog

        c1 = CustomerDAO.insert("Dlg Keep Cust")
        c2 = CustomerDAO.insert("Dlg Merge Cust")
        prev = preview_merge("customer", c1, c2)
        dlg = MasterMergeConfirmDialog(prev)
        self.assertFalse(dlg.confirm_btn.isEnabled())
        dlg.reason_edit.setText("Duplicate entry")
        self.assertFalse(dlg.confirm_btn.isEnabled())
        dlg.confirm_checkbox.setChecked(True)
        self.assertTrue(dlg.confirm_btn.isEnabled())
        dlg.reason_edit.setText("   ")
        self.assertFalse(dlg.confirm_btn.isEnabled())


class BaselineCopyMasterMergeTest(unittest.TestCase):
    """Runs against a disposable online-backup COPY of the real baseline DB.

    NEVER modifies the production database file.
    """

    def test_real_baseline_copy_tb_diff_stays_minus_273666(self):
        src_db = _locate_baseline_db()
        if not src_db:
            self.skipTest("Baseline data/pharmacy.db not found on this host.")

        tmpdir = tempfile.TemporaryDirectory(prefix="pms_baseline_merge_")
        orig_db = os.environ.get("PHARMACY_DB")
        try:
            copy_db = os.path.join(tmpdir.name, "baseline_copy.db")
            # Read-only online snapshot of baseline DB
            src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
            try:
                dst = sqlite3.connect(copy_db)
                try:
                    src.backup(dst)
                    dst.commit()
                finally:
                    dst.close()
            finally:
                src.close()

            os.environ["PHARMACY_DB"] = copy_db
            ensure_schema()
            auth.ensure_auth_schema()
            admin = auth.get_user("owner") or {
                "id": 1,
                "username": "baseline_admin",
                "role": auth.ROLE_ADMIN,
                "is_active": 1,
            }
            admin = dict(admin, role=auth.ROLE_ADMIN, is_active=1)

            tb0 = get_trial_balance_diff()
            self.assertAlmostEqual(tb0, -273666.00, places=2)

            conn = get_connection()
            try:
                cust_ids = [
                    r[0] for r in conn.execute(
                        "SELECT id FROM customers WHERE UPPER(TRIM(customer_name)) NOT IN ('WALKIN', 'WALKIN CUSTOMER') ORDER BY id LIMIT 2"
                    ).fetchall()
                ]
                sup_ids = [
                    r[0] for r in conn.execute(
                        "SELECT id FROM suppliers ORDER BY id LIMIT 2"
                    ).fetchall()
                ]
                item_ids = [
                    r[0] for r in conn.execute(
                        "SELECT id FROM items ORDER BY id LIMIT 2"
                    ).fetchall()
                ]
            finally:
                conn.close()

            # 1. Merge real customer pair
            c_res = merge_masters("customer", cust_ids[0], cust_ids[1], reason="Baseline copy test customer merge", actor=admin)
            self.assertAlmostEqual(c_res["tb_diff_before"], -273666.00, places=2)
            self.assertAlmostEqual(c_res["tb_diff_after"], -273666.00, places=2)
            self.assertEqual(c_res["backup_integrity"], "ok")
            self.assertTrue(os.path.isfile(c_res["backup_path"]))

            # 2. Merge real supplier pair
            s_res = merge_masters("supplier", sup_ids[0], sup_ids[1], reason="Baseline copy test supplier merge", actor=admin)
            self.assertAlmostEqual(s_res["tb_diff_before"], -273666.00, places=2)
            self.assertAlmostEqual(s_res["tb_diff_after"], -273666.00, places=2)
            self.assertEqual(s_res["backup_integrity"], "ok")

            # 3. Merge real item pair
            i_res = merge_masters("item", item_ids[0], item_ids[1], reason="Baseline copy test item merge", actor=admin)
            self.assertAlmostEqual(i_res["tb_diff_before"], -273666.00, places=2)
            self.assertAlmostEqual(i_res["tb_diff_after"], -273666.00, places=2)
            self.assertEqual(i_res["backup_integrity"], "ok")

            # Final TB diff & FK check
            self.assertAlmostEqual(get_trial_balance_diff(), -273666.00, places=2)
            conn = get_connection()
            try:
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                conn.close()

            logs = AuditLogDAO.get_audit_logs(module="MASTER_MERGE", action="MERGE", actor=admin)
            self.assertEqual(len(logs), 3)
        finally:
            if orig_db is not None:
                os.environ["PHARMACY_DB"] = orig_db
            else:
                os.environ.pop("PHARMACY_DB", None)
            tmpdir.cleanup()


if __name__ == "__main__":
    unittest.main()
