"""Comprehensive acceptance and integration tests for Tasks 1-8 of the Financial Year system.

Runs strictly against isolated temporary SQLite databases; never touches production data.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import date
from unittest import mock

from database import auth, backup_restore, financial_year
from database.account_roles import (
    ensure_account_groups,
    ensure_system_ledgers,
    migrate_legacy_ledger_groups,
)
from database.balance_sheet_dao import BalanceSheetDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import CreditNoteDAO
from database.customer_dao import CustomerDAO
from database.customer_receipt_dao import CustomerReceiptDAO
from database.debit_note_dao import DebitNoteDAO
from database.item_dao import ItemDAO
from database.journal_dao import JournalDAO
from database.ledger_dao import LedgerDAO
from database.ledger_report_dao import LedgerReportDAO
from database.profit_loss_dao import ProfitLossDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.supplier_dao import SupplierDAO
from database.supplier_payment_dao import SupplierPaymentDAO
from database.trial_balance_dao import TrialBalanceDAO
from core.doc_formatter import format_document_number, format_sales_bill_number

try:
    from PySide6.QtCore import QDate
    from PySide6.QtWidgets import QApplication, QMessageBox

    HAS_PYSIDE6 = True
except ImportError:
    HAS_PYSIDE6 = False


def _ensure_qt():
    if not HAS_PYSIDE6:
        return None
    return QApplication.instance() or QApplication([])


def _seed_master_data() -> dict:
    """Seed one supplier, customer, item, batch, and ensured system ledgers."""
    ensure_account_groups()
    ensure_system_ledgers()
    migrate_legacy_ledger_groups()

    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO units (unit_name) VALUES (?)", ("Strip",)
        )
        unit_id = conn.execute(
            "SELECT id FROM units WHERE unit_name = 'Strip'"
        ).fetchone()[0]
        conn.execute(
            "INSERT OR IGNORE INTO companies (company_name, short_name) VALUES (?, ?)",
            ("FY Test Pharma", "FYTP"),
        )
        company_id = conn.execute(
            "SELECT id FROM companies WHERE company_name = 'FY Test Pharma'"
        ).fetchone()[0]
        conn.commit()
    finally:
        conn.close()

    sup_id = SupplierDAO.insert(supplier_name="FY Supplier", opening_balance=0.0)
    cust_id = CustomerDAO.insert(customer_name="FY Customer", opening_balance=0.0)
    migrate_legacy_ledger_groups()
    item_id = ItemDAO.insert(
        item_name="FY Test Medicine",
        unit_id=unit_id,
        company_id=company_id,
        pack_size="1x10",
        tax_structure="0%",
        mrp=100.0,
        rate=60.0,
    )
    PurchaseDAO.insert_invoice(
        voucher_no="SEED-PUR-001",
        voucher_date="2026-04-10",
        voucher_time="10:00",
        purchase_type="Cash",
        supplier_id=sup_id,
        invoice_no="INV-SEED-1",
        invoice_date="2026-04-10",
        invoice_net_amount=600.0,
        bill_discount=0.0,
        due_date="2026-05-10",
        total_amount=600.0,
        gst_amount=0.0,
        debit_note_amount=0.0,
        other_amount=0.0,
        paid_amount=600.0,
        round_off=0.0,
        net_amount=600.0,
        remarks="",
        items=[
            {
                "item_id": item_id,
                "pack_size": "1x10",
                "pay_qty": 100.0,
                "free_qty": 0.0,
                "batch_no": "BATCH-FY-01",
                "expiry": "12/30",
                "rate": 6.0,
                "mrp": 10.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 600.0,
                "purchase_rate": 6.0,
                "net_rate": 6.0,
                "pp": 6.0,
            }
        ],
    )
    conn = get_connection()
    try:
        batch_id = conn.execute(
            "SELECT id FROM stock_batches WHERE item_id = ? AND batch_no = 'BATCH-FY-01'",
            (item_id,),
        ).fetchone()[0]
    finally:
        conn.close()

    return {
        "supplier_id": sup_id,
        "customer_id": cust_id,
        "item_id": item_id,
        "batch_id": batch_id,
    }


class _IsolatedDBCase(unittest.TestCase):
    def setUp(self):
        self._orig_env = os.environ.get("PHARMACY_DB")
        self._tmp = tempfile.TemporaryDirectory(prefix="pms_fy_complete_")
        self.db_path = os.path.join(self._tmp.name, "test_pharmacy.db")
        os.environ["PHARMACY_DB"] = self.db_path
        os.environ["PHARMACY_TEST_SAFE_DB"] = os.path.abspath(self.db_path)
        financial_year.consume_rollover_notifications()
        financial_year.consume_rollover_errors()
        init_database()
        financial_year.ensure_financial_year_schema()
        auth.ensure_auth_schema()

    def tearDown(self):
        if self._orig_env is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self._orig_env
        try:
            self._tmp.cleanup()
        except OSError:
            pass


class TestTask1AutoRollover(_IsolatedDBCase):
    def test_01_financial_year_for_date_boundaries(self):
        self.assertEqual(
            financial_year.financial_year_for_date(date(2027, 3, 31)),
            {"name": "2026-2027", "start_date": "2026-04-01", "end_date": "2027-03-31"},
        )
        self.assertEqual(
            financial_year.financial_year_for_date(date(2027, 4, 1)),
            {"name": "2027-2028", "start_date": "2027-04-01", "end_date": "2028-03-31"},
        )
        self.assertEqual(
            financial_year.financial_year_for_date("2028-01-15"),
            {"name": "2027-2028", "start_date": "2027-04-01", "end_date": "2028-03-31"},
        )

    def test_02_auto_rollover_on_april_first_with_verified_backup_and_one_time_notice(self):
        fy1 = financial_year.create_financial_year(
            "2026-2027", "2026-04-01", "2027-03-31", activate=True
        )
        self.assertEqual(fy1["name"], "2026-2027")

        rolled = financial_year.ensure_default_financial_year(today=date(2027, 4, 1))
        self.assertEqual(rolled["name"], "2027-2028")
        self.assertEqual(rolled["is_active"], 1)

        backup_dir = os.path.join(os.path.dirname(self.db_path), "backups")
        backups = [f for f in os.listdir(backup_dir) if f.endswith(".db")]
        self.assertGreaterEqual(len(backups), 1)
        val = backup_restore.validate_backup(os.path.join(backup_dir, backups[0]))
        self.assertTrue(val["valid"], val)

        notices = financial_year.consume_rollover_notifications()
        self.assertEqual(
            notices,
            [
                "New Financial Year 2027-2028 started. "
                "Previous year data is safe and accessible under Viewing FY."
            ],
        )
        # Subsequent call in the same FY produces zero duplicate notifications
        again = financial_year.ensure_default_financial_year(today=date(2027, 4, 2))
        self.assertEqual(again["id"], rolled["id"])
        self.assertEqual(financial_year.consume_rollover_notifications(), [])

    def test_03_auto_rollover_loops_multiple_missed_years(self):
        financial_year.create_financial_year(
            "2026-2027", "2026-04-01", "2027-03-31", activate=True
        )
        rolled = financial_year.ensure_default_financial_year(today=date(2029, 5, 10))
        self.assertEqual(rolled["name"], "2029-2030")
        names = [y["name"] for y in financial_year.get_financial_years()]
        self.assertEqual(names, ["2026-2027", "2027-2028", "2028-2029", "2029-2030"])

    def test_04_failed_pre_switch_backup_aborts_rollover_and_manual_switch(self):
        fy1 = financial_year.create_financial_year(
            "2026-2027", "2026-04-01", "2027-03-31", activate=True
        )
        fy2 = financial_year.create_financial_year(
            "2027-2028", "2027-04-01", "2028-03-31", activate=False
        )

        # Validation failure during auto-rollover aborts and stays on old FY
        with mock.patch.object(
            backup_restore,
            "validate_backup",
            return_value={"valid": False, "reason": "Simulated corrupt backup"},
        ):
            res = financial_year.ensure_default_financial_year(today=date(2027, 4, 1))
            self.assertEqual(res["id"], fy1["id"])
            self.assertEqual(financial_year.get_active_financial_year()["id"], fy1["id"])
            errs = financial_year.consume_rollover_errors()
            self.assertEqual(len(errs), 1)
            self.assertIn("aborted", errs[0].lower())

        # Backup exception during manual switch raises and leaves old FY active
        with mock.patch.object(
            backup_restore,
            "create_backup",
            side_effect=backup_restore.BackupError("Disk full"),
        ):
            with self.assertRaises(financial_year.FinancialYearError):
                financial_year.set_active_financial_year(fy2["id"])
            self.assertEqual(financial_year.get_active_financial_year()["id"], fy1["id"])


class TestTasks2And3Numbering(_IsolatedDBCase):
    def test_05_sales_purchase_cn_dn_restart_001_per_fy_with_legacy_preserved(self):
        seed = _seed_master_data()
        fy26 = financial_year.create_financial_year(
            "2026-2027", "2026-04-01", "2027-03-31", activate=True
        )
        fy27 = financial_year.create_financial_year(
            "2027-2028", "2027-04-01", "2028-03-31", activate=False
        )

        # Insert legacy plain number and existing 2026-2027 numbers directly
        conn = get_connection()
        try:
            conn.execute(
                """INSERT INTO sales_invoices
                   (bill_no, sale_date, sale_time, sale_type, customer_id, patient_name,
                    doctor_id, discount, paid_amount, total_amount, round_off, net_amount, remarks)
                   VALUES (?, ?, '', 'Cash', ?, 'Legacy Plain', NULL, 0, 10, 10, 0, 10, '')""",
                ("5000", "2026-04-12", seed["customer_id"]),
            )
            conn.execute(
                """INSERT INTO sales_invoices
                   (bill_no, sale_date, sale_time, sale_type, customer_id, patient_name,
                    doctor_id, discount, paid_amount, total_amount, round_off, net_amount, remarks)
                   VALUES (?, ?, '', 'Cash', ?, 'Existing FY', NULL, 0, 10, 10, 0, 10, '')""",
                ("2026-2027-1911", "2026-10-01", seed["customer_id"]),
            )
            conn.execute(
                """INSERT INTO sales_invoices
                   (bill_no, sale_date, sale_time, sale_type, customer_id, patient_name,
                    doctor_id, discount, paid_amount, total_amount, round_off, net_amount, remarks)
                   VALUES (?, ?, '', 'Cash', ?, 'Old Migrated', NULL, 0, 10, 10, 0, 10, '')""",
                ("2026-2027-Cash-187-S72213", "2026-10-02", seed["customer_id"]),
            )
            conn.commit()
        finally:
            conn.close()

        # In 2026-2027: ignores plain "5000" and "2026-2027-Cash-187-S72213", increments 1911 -> 1912
        self.assertEqual(SalesDAO.generate_next_bill_no(), "2026-2027-1912")
        self.assertEqual(format_sales_bill_number("2026-2027-1911"), "1911")

        # Activate 2027-2028 -> Sales, Purchase, CN, DN all restart at 001
        financial_year.set_active_financial_year(fy27["id"])
        self.assertEqual(SalesDAO.generate_next_bill_no(), "2027-2028-001")
        self.assertEqual(format_sales_bill_number("2027-2028-001"), "001")
        self.assertEqual(PurchaseDAO.generate_next_voucher_no("Credit"), "2027-2028-Credit-001")
        self.assertEqual(PurchaseDAO.generate_next_voucher_no("Cash"), "2027-2028-Cash-001")
        self.assertEqual(CreditNoteDAO.generate_next_voucher_no(), "2027-2028-CreditNote-001")
        self.assertEqual(DebitNoteDAO.generate_next_voucher_no(), "2027-2028-DebitNote-001")

        # Both 2026-2027-001 and 2027-2028-001 can coexist safely
        s26 = SalesDAO.insert_invoice(
            bill_no="2026-2027-001",
            sale_date="2026-06-01",
            sale_time="10:00",
            sale_type="Cash",
            customer_id=seed["customer_id"],
            patient_name="Pat 26",
            doctor_id=None,
            discount=0.0,
            paid_amount=10.0,
            total_amount=10.0,
            round_off=0.0,
            net_amount=10.0,
            remarks="",
            items=[
                {
                    "item_id": seed["item_id"],
                    "stock_batch_id": seed["batch_id"],
                    "pack_size": "1x10",
                    "location": "",
                    "batch_no": "BATCH-FY-01",
                    "expiry": "12/30",
                    "mrp": 10.0,
                    "sale_qty": 1.0,
                    "discount_amount": 0.0,
                    "amount": 10.0,
                }
            ],
        )
        s27 = SalesDAO.insert_invoice(
            bill_no=None,
            sale_date="2027-04-01",
            sale_time="10:00",
            sale_type="Cash",
            customer_id=seed["customer_id"],
            patient_name="Pat 27",
            doctor_id=None,
            discount=0.0,
            paid_amount=10.0,
            total_amount=10.0,
            round_off=0.0,
            net_amount=10.0,
            remarks="",
            items=[
                {
                    "item_id": seed["item_id"],
                    "stock_batch_id": seed["batch_id"],
                    "pack_size": "1x10",
                    "location": "",
                    "batch_no": "BATCH-FY-01",
                    "expiry": "12/30",
                    "mrp": 10.0,
                    "sale_qty": 1.0,
                    "discount_amount": 0.0,
                    "amount": 10.0,
                }
            ],
        )
        self.assertEqual(SalesDAO.get_by_id(s26)["bill_no"], "2026-2027-001")
        self.assertEqual(SalesDAO.get_by_id(s27)["bill_no"], "2027-2028-001")

    def test_06_receipt_payment_journal_annual_0001_ignoring_old_format(self):
        seed = _seed_master_data()
        # With NO rows in financial_years -> preserves legacy fallback CR-0001/SP-0001/JV-0001
        self.assertEqual(CustomerReceiptDAO.generate_next_voucher_no(), "CR-0001")
        self.assertEqual(SupplierPaymentDAO.generate_next_voucher_no(), "SP-0001")
        self.assertEqual(JournalDAO.generate_next_voucher_no(), "JV-0001")

        # Seed old-format CR-0007, SP-0009, JV-0012 rows
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO customer_receipts (voucher_no, receipt_date, customer_id, amount) VALUES (?, ?, ?, ?)",
                ("CR-0007", "2026-08-01", seed["customer_id"], 50.0),
            )
            conn.execute(
                "INSERT INTO supplier_payments (voucher_no, payment_date, supplier_id, amount) VALUES (?, ?, ?, ?)",
                ("SP-0009", "2026-08-01", seed["supplier_id"], 50.0),
            )
            conn.execute(
                "INSERT INTO journal_entries (voucher_no, entry_date, narration) VALUES (?, ?, '')",
                ("JV-0012", "2026-08-01"),
            )
            conn.commit()
        finally:
            conn.close()

        financial_year.create_financial_year(
            "2026-2027", "2026-04-01", "2027-03-31", activate=True
        )
        fy27 = financial_year.create_financial_year(
            "2027-2028", "2027-04-01", "2028-03-31", activate=False
        )
        financial_year.set_active_financial_year(fy27["id"])

        self.assertEqual(CustomerReceiptDAO.generate_next_voucher_no(), "2027-2028-CR-0001")
        self.assertEqual(SupplierPaymentDAO.generate_next_voucher_no(), "2027-2028-SP-0001")
        self.assertEqual(JournalDAO.generate_next_voucher_no(), "2027-2028-JV-0001")

        # Legacy format display still works via format_document_number
        self.assertEqual(format_document_number("CR-0007"), "0007")
        self.assertEqual(format_document_number("2027-2028-CR-0001"), "0001")


class TestTask4ConcurrencyAndRetry(_IsolatedDBCase):
    def test_07_two_thread_concurrent_inserts_all_daos_no_duplicates_no_crash(self):
        seed = _seed_master_data()
        financial_year.create_financial_year(
            "2027-2028", "2027-04-01", "2028-03-31", activate=True
        )
        cash_ledger = LedgerDAO.get_by_system_role("CASH")["id"]
        bank_ledger = LedgerDAO.get_by_system_role("BANK")["id"]

        def _run_concurrent(fn):
            barrier = threading.Barrier(2)
            results = []
            errors = []

            def _worker(idx):
                try:
                    barrier.wait(timeout=5)
                    results.append(fn(idx))
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=_worker, args=(0,))
            t2 = threading.Thread(target=_worker, args=(1,))
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)
            self.assertEqual(errors, [], f"Concurrent error: {errors}")
            self.assertEqual(len(results), 2)
            return results

        # 1. Sales (one with colliding stale provisional number + one auto)
        sale_ids = _run_concurrent(
            lambda idx: SalesDAO.insert_invoice(
                bill_no="2027-2028-001" if idx == 0 else None,
                sale_date="2027-04-05",
                sale_time="10:00",
                sale_type="Cash",
                customer_id=seed["customer_id"],
                patient_name=f"Concurrent Pat {idx}",
                doctor_id=None,
                discount=0.0,
                paid_amount=10.0,
                total_amount=10.0,
                round_off=0.0,
                net_amount=10.0,
                remarks="",
                items=[
                    {
                        "item_id": seed["item_id"],
                        "stock_batch_id": seed["batch_id"],
                        "pack_size": "1x10",
                        "location": "",
                        "batch_no": "BATCH-FY-01",
                        "expiry": "12/30",
                        "mrp": 10.0,
                        "sale_qty": 1.0,
                        "discount_amount": 0.0,
                        "amount": 10.0,
                    }
                ],
            )
        )
        sale_nos = {SalesDAO.get_by_id(sid)["bill_no"] for sid in sale_ids}
        self.assertEqual(sale_nos, {"2027-2028-001", "2027-2028-002"})

        # 2. Purchase (BOTH pass colliding stale provisional voucher_no!)
        pur_ids = _run_concurrent(
            lambda idx: PurchaseDAO.insert_invoice(
                voucher_no="2027-2028-Cash-001",
                voucher_date="2027-04-05",
                voucher_time="10:00",
                purchase_type="Cash",
                supplier_id=seed["supplier_id"],
                invoice_no=f"CONC-PUR-{idx}",
                invoice_date="2027-04-05",
                invoice_net_amount=60.0,
                bill_discount=0.0,
                due_date="2027-05-05",
                total_amount=60.0,
                gst_amount=0.0,
                debit_note_amount=0.0,
                other_amount=0.0,
                paid_amount=60.0,
                round_off=0.0,
                net_amount=60.0,
                remarks="",
                items=[
                    {
                        "item_id": seed["item_id"],
                        "pack_size": "1x10",
                        "pay_qty": 10.0,
                        "free_qty": 0.0,
                        "batch_no": "BATCH-FY-01",
                        "expiry": "12/30",
                        "rate": 6.0,
                        "mrp": 10.0,
                        "discount": 0.0,
                        "gst_percent": 0.0,
                        "gst_amount": 0.0,
                        "amount": 60.0,
                        "purchase_rate": 6.0,
                        "net_rate": 6.0,
                        "pp": 6.0,
                    }
                ],
            )
        )
        pur_nos = {PurchaseDAO.get_by_id(pid)["voucher_no"] for pid in pur_ids}
        self.assertEqual(pur_nos, {"2027-2028-Cash-001", "2027-2028-Cash-002"})

        # 3. Credit Note (BOTH pass stale provisional number)
        cn_ids = _run_concurrent(
            lambda idx: CreditNoteDAO.insert_credit_note(
                {
                    "voucher_no": "2027-2028-CreditNote-001",
                    "voucher_date": "2027-04-06",
                    "customer_id": seed["customer_id"],
                    "total_amount": 10.0,
                    "add_to_ledger": True,
                },
                [
                    {
                        "item_id": seed["item_id"],
                        "stock_batch_id": seed["batch_id"],
                        "batch_no": "BATCH-FY-01",
                        "expiry": "12/30",
                        "rate": 10.0,
                        "mrp": 10.0,
                        "return_qty": 1.0,
                        "amount": 10.0,
                    }
                ],
            )
        )
        cn_nos = {CreditNoteDAO.get_by_id(cid)["voucher_no"] for cid in cn_ids}
        self.assertEqual(cn_nos, {"2027-2028-CreditNote-001", "2027-2028-CreditNote-002"})

        # 4. Debit Note
        dn_ids = _run_concurrent(
            lambda idx: DebitNoteDAO.insert_debit_note(
                {
                    "voucher_no": "2027-2028-DebitNote-001",
                    "voucher_date": "2027-04-06",
                    "supplier_id": seed["supplier_id"],
                    "total_amount": 6.0,
                    "add_to_ledger": True,
                },
                [
                    {
                        "item_id": seed["item_id"],
                        "stock_batch_id": seed["batch_id"],
                        "batch_no": "BATCH-FY-01",
                        "expiry": "12/30",
                        "rate": 6.0,
                        "mrp": 10.0,
                        "return_qty": 1.0,
                        "amount": 6.0,
                    }
                ],
            )
        )
        dn_nos = {DebitNoteDAO.get_by_id(did)["voucher_no"] for did in dn_ids}
        self.assertEqual(dn_nos, {"2027-2028-DebitNote-001", "2027-2028-DebitNote-002"})

        # 5. Customer Receipt
        cr_ids = _run_concurrent(
            lambda idx: CustomerReceiptDAO.insert_receipt(
                {
                    "receipt_date": "2027-04-06",
                    "customer_id": seed["customer_id"],
                    "receipt_mode": "Cash",
                    "amount": 15.0,
                },
                allocations=[],
            )
        )
        cr_nos = {CustomerReceiptDAO.get_by_id(rid)["voucher_no"] for rid in cr_ids}
        self.assertEqual(cr_nos, {"2027-2028-CR-0001", "2027-2028-CR-0002"})

        # 6. Supplier Payment
        sp_ids = _run_concurrent(
            lambda idx: SupplierPaymentDAO.insert_payment(
                {
                    "payment_date": "2027-04-06",
                    "supplier_id": seed["supplier_id"],
                    "payment_mode": "Cash",
                    "amount": 15.0,
                },
                allocations=[],
            )
        )
        sp_nos = {SupplierPaymentDAO.get_by_id(pid)["voucher_no"] for pid in sp_ids}
        self.assertEqual(sp_nos, {"2027-2028-SP-0001", "2027-2028-SP-0002"})

        # 7. Journal Entry
        jv_ids = _run_concurrent(
            lambda idx: JournalDAO.insert_entry(
                {"entry_date": "2027-04-06", "narration": f"Concurrent {idx}"},
                [
                    {"ledger_id": cash_ledger, "debit": 10.0, "credit": 0.0},
                    {"ledger_id": bank_ledger, "debit": 0.0, "credit": 10.0},
                ],
            )
        )
        jv_nos = {JournalDAO.get_by_id(jid)["voucher_no"] for jid in jv_ids}
        self.assertEqual(jv_nos, {"2027-2028-JV-0001", "2027-2028-JV-0002"})


class TestTask6OpeningBalanceSync(_IsolatedDBCase):
    def test_08_customer_and_supplier_opening_balance_sync_reflects_in_ledger_report(self):
        cid = CustomerDAO.insert(customer_name="Sync Customer", opening_balance=100.0)
        cust = CustomerDAO.get_by_id(cid)
        ledger = LedgerDAO.get_ledger_by_id(cust["ledger_id"])
        self.assertEqual(ledger["opening_balance"], 100.0)
        self.assertEqual(ledger["opening_balance_type"], "Debit")

        # Update customer opening balance negative (credit advance)
        CustomerDAO.update(cid, "Sync Customer", opening_balance=-250.0)
        ledger = LedgerDAO.get_ledger_by_id(cust["ledger_id"])
        self.assertEqual(ledger["opening_balance"], 250.0)
        self.assertEqual(ledger["opening_balance_type"], "Credit")
        rep = LedgerReportDAO.get_customer_ledger(cid, "2026-04-01", "2027-03-31")
        self.assertEqual(rep["opening_balance"], 250.0)
        self.assertEqual(rep["opening_balance_type"], "CR")

        # Supplier: >=0 Credit, <0 Debit
        sid = SupplierDAO.insert(supplier_name="Sync Supplier", opening_balance=500.0)
        sup = SupplierDAO.get_by_id(sid)
        SupplierDAO.update(sid, "Sync Supplier", opening_balance=-150.0)
        s_ledger = LedgerDAO.get_ledger_by_id(sup["ledger_id"])
        self.assertEqual(s_ledger["opening_balance"], 150.0)
        self.assertEqual(s_ledger["opening_balance_type"], "Debit")
        s_rep = LedgerReportDAO.get_supplier_ledger(sid, "2026-04-01", "2027-03-31")
        self.assertEqual(s_rep["opening_balance"], 150.0)
        self.assertEqual(s_rep["opening_balance_type"], "DR")


class TestTask7ClosingJournal(_IsolatedDBCase):
    def test_09_closing_journal_balances_balance_sheet_and_preserves_pl_and_permissions(self):
        admin = auth.create_first_admin("fyadmin", "admin-pass-1")
        staff = auth.create_user(admin, "fystaff", "staff-pass-1", auth.ROLE_PHARMACIST_STAFF)

        seed = _seed_master_data()
        fy26 = financial_year.create_financial_year(
            "2026-2027", "2026-04-01", "2027-03-31", activate=True
        )
        # Sale in FY 2026-2027: Revenue 1000 against Purchase 600 -> Net Profit 400
        SalesDAO.insert_invoice(
            bill_no=None,
            sale_date="2026-11-15",
            sale_time="11:00",
            sale_type="Cash",
            customer_id=seed["customer_id"],
            patient_name="Profit Patient",
            doctor_id=None,
            discount=0.0,
            paid_amount=1000.0,
            total_amount=1000.0,
            round_off=0.0,
            net_amount=1000.0,
            remarks="",
            items=[
                {
                    "item_id": seed["item_id"],
                    "stock_batch_id": seed["batch_id"],
                    "pack_size": "1x10",
                    "location": "",
                    "batch_no": "BATCH-FY-01",
                    "expiry": "12/30",
                    "mrp": 100.0,
                    "sale_qty": 10.0,
                    "discount_amount": 0.0,
                    "amount": 1000.0,
                }
            ],
        )

        # Before closing: P&L = 400 Profit, Balance Sheet is UNBALANCED (Diff = 400)
        pl_before = ProfitLossDAO.get_profit_loss("2026-04-01", "2027-03-31")
        self.assertAlmostEqual(pl_before["totals"]["total_income"], 1000.0, places=2)
        self.assertAlmostEqual(pl_before["totals"]["total_expenses"], 600.0, places=2)
        self.assertAlmostEqual(pl_before["totals"]["net_result"], 400.0, places=2)
        bs_before = BalanceSheetDAO.get_balance_sheet("2027-03-31")
        self.assertEqual(bs_before["totals"]["status"], "UNBALANCED")

        # Staff cannot close FY
        with self.assertRaises(auth.PermissionDenied):
            financial_year.close_financial_year(fy26["id"], actor=staff)

        # Admin closes FY 2026-2027 -> creates journal dated 2027-03-31
        closed = financial_year.close_financial_year(fy26["id"], actor=admin)
        self.assertEqual(closed["entry_date"], "2027-03-31")
        self.assertAlmostEqual(closed["net_profit"], 400.0, places=2)
        self.assertTrue(closed["voucher_no"].startswith("2026-2027-JV-"))

        # Duplicate close is blocked
        with self.assertRaises(financial_year.FinancialYearError):
            financial_year.close_financial_year(fy26["id"], actor=admin)

        # Balance Sheet as of 2027-03-31 is now BALANCED!
        bs_after = BalanceSheetDAO.get_balance_sheet("2027-03-31")
        self.assertEqual(bs_after["totals"]["status"], "BALANCED")
        self.assertAlmostEqual(bs_after["totals"]["difference"], 0.0, places=2)
        self.assertAlmostEqual(bs_after["totals"]["total_equity"], 400.0, places=2)
        self.assertEqual(bs_after["unclassified"], [])

        # Trial Balance remains balanced
        tb = TrialBalanceDAO.get_trial_balance("2027-03-31")
        self.assertTrue(tb["totals"]["balanced"])

        # Profit & Loss for closed FY 2026-2027 STILL reports accurate operating P&L!
        pl_after = ProfitLossDAO.get_profit_loss("2026-04-01", "2027-03-31")
        self.assertAlmostEqual(pl_after["totals"]["total_income"], 1000.0, places=2)
        self.assertAlmostEqual(pl_after["totals"]["total_expenses"], 600.0, places=2)
        self.assertAlmostEqual(pl_after["totals"]["net_result"], 400.0, places=2)

        # Reopening reverses the closing journal cleanly and unblocks re-closing
        financial_year.reopen_financial_year(fy26["id"], actor=admin)
        bs_reopened = BalanceSheetDAO.get_balance_sheet("2027-03-31")
        self.assertEqual(bs_reopened["totals"]["status"], "UNBALANCED")
        reclosed = financial_year.close_financial_year(fy26["id"], actor=admin)
        self.assertEqual(reclosed["entry_date"], "2027-03-31")


@unittest.skipUnless(HAS_PYSIDE6, "PySide6 required for UI tests")
class TestTasks5And8UI(_IsolatedDBCase):
    def test_10_previous_year_confirmation_in_voucher_screens_and_live_fy_switch(self):
        app = _ensure_qt()
        seed = _seed_master_data()
        fy26 = financial_year.create_financial_year(
            "2026-2027", "2026-04-01", "2027-03-31", activate=True
        )
        fy27 = financial_year.create_financial_year(
            "2027-2028", "2027-04-01", "2028-03-31", activate=False
        )

        # Seed a 2026-2027 journal & receipt BEFORE switching to 2027-2028
        cash_ledger = LedgerDAO.get_by_system_role("CASH")["id"]
        bank_ledger = LedgerDAO.get_by_system_role("BANK")["id"]
        eid26 = JournalDAO.insert_entry(
            {"entry_date": "2026-10-10", "narration": "FY26 Entry"},
            [
                {"ledger_id": cash_ledger, "debit": 25.0, "credit": 0.0},
                {"ledger_id": bank_ledger, "debit": 0.0, "credit": 25.0},
            ],
        )
        old_jv = JournalDAO.get_by_id(eid26)

        from ui.main_window import PharmacyMainWindow
        from screens.journal_entry import _JournalEntryDialog
        from screens.customer_receipt import _CustomerReceiptEntryDialog
        from screens.supplier_payment import _SupplierPaymentEntryDialog
        from screens.credit_note import _CreditNoteEntryDialog
        from screens.debit_note import _DebitNoteEntryDialog
        from screens.purchase_invoice import _InvoiceDialog
        from screens.counter_sale import CounterSalePage

        win = PharmacyMainWindow(initialize_database=False)
        cs_page = CounterSalePage()
        pur_dlg = _InvoiceDialog()
        cr_dlg = _CustomerReceiptEntryDialog()
        sp_dlg = _SupplierPaymentEntryDialog()
        cn_dlg = _CreditNoteEntryDialog()
        dn_dlg = _DebitNoteEntryDialog()
        jv_dlg = _JournalEntryDialog()
        for w in (win, cs_page, pur_dlg, cr_dlg, sp_dlg, cn_dlg, dn_dlg, jv_dlg):
            self.addCleanup(lambda obj=w: (obj.close(), obj.deleteLater()))

        # Initially active is 2026-2027 -> check initial provisional numbers
        self.assertIn("2026-2027", win._nav.fy_button.text())
        self.assertEqual(cr_dlg._full_voucher_no, "2026-2027-CR-0001")

        # Task 8: Switch active FY to 2027-2028 without restart -> UI updates live!
        signals_seen = []
        win.active_financial_year_changed.connect(lambda fy: signals_seen.append(fy["name"]))
        financial_year.set_active_financial_year(fy27["id"])
        app.processEvents()

        self.assertEqual(signals_seen, ["2027-2028"])
        self.assertEqual(win._nav.fy_button.text(), "Viewing FY 2027-2028")
        self.assertEqual(cs_page._sale_panel._full_bill_no, "2027-2028-001")
        self.assertEqual(pur_dlg._full_voucher_no, "2027-2028-Credit-001")
        self.assertEqual(cr_dlg._full_voucher_no, "2027-2028-CR-0001")
        self.assertEqual(sp_dlg._full_voucher_no, "2027-2028-SP-0001")
        self.assertEqual(cn_dlg._full_voucher_no, "2027-2028-CreditNote-001")
        self.assertEqual(dn_dlg._full_voucher_no, "2027-2028-DebitNote-001")
        self.assertEqual(jv_dlg._full_voucher_no, "2027-2028-JV-0001")

        # Task 5: Editing a 2026-2027 Journal while 2027-2028 is active asks confirmation & preserves year
        questions = []
        warnings = []

        def _fake_q(parent, title, text, *args, **kwargs):
            questions.append(text)
            return QMessageBox.Yes

        old_entry_full = JournalDAO.get_by_id(eid26)
        old_items = JournalDAO.get_items(eid26)
        edit_jv = _JournalEntryDialog(entry=old_entry_full, items=old_items)
        self.addCleanup(lambda: (edit_jv.close(), edit_jv.deleteLater()))
        edit_jv.narration_edit.setText("FY26 Edited Safely")

        with mock.patch("ui.fy_view.QMessageBox.question", side_effect=_fake_q), mock.patch(
            "ui.fy_view.QMessageBox.warning", side_effect=lambda *a, **kw: warnings.append(a)
        ):
            edit_jv._on_save()

        self.assertEqual(len(questions), 1)
        self.assertEqual(
            questions[0],
            "This date belongs to FY 2026-2027. The change will post in that year. Continue?",
        )
        updated = JournalDAO.get_by_id(eid26)
        self.assertEqual(updated["entry_date"], "2026-10-10")
        self.assertEqual(updated["voucher_no"], old_jv["voucher_no"])
        self.assertEqual(updated["narration"], "FY26 Edited Safely")

        # Date belonging to NO existing FY is blocked!
        warnings.clear()
        edit_jv.entry_date.setDate(QDate(2019, 5, 1))
        with mock.patch("ui.fy_view.QMessageBox.warning", side_effect=lambda *a, **kw: warnings.append(a)):
            edit_jv._on_save()
        self.assertEqual(len(warnings), 1)
        self.assertEqual(JournalDAO.get_by_id(eid26)["entry_date"], "2026-10-10")

    def test_11_startup_shows_one_time_rollover_notification_in_main_window(self):
        app = _ensure_qt()
        financial_year.create_financial_year(
            "2026-2027", "2026-04-01", "2027-03-31", activate=True
        )
        financial_year.ensure_default_financial_year(today=date(2027, 4, 1))

        infos = []
        from ui.main_window import PharmacyMainWindow

        with mock.patch(
            "ui.main_window.QMessageBox.information",
            side_effect=lambda parent, title, text, *a, **kw: infos.append((title, text)),
        ):
            win = PharmacyMainWindow(initialize_database=False)
            self.addCleanup(lambda: (win.close(), win.deleteLater()))
            app.processEvents()

        self.assertEqual(len(infos), 1)
        self.assertIn("New Financial Year 2027-2028 started", infos[0][1])

        # Restart / second window shows NO second notification
        infos.clear()
        with mock.patch(
            "ui.main_window.QMessageBox.information",
            side_effect=lambda parent, title, text, *a, **kw: infos.append((title, text)),
        ):
            win2 = PharmacyMainWindow(initialize_database=False)
            self.addCleanup(lambda: (win2.close(), win2.deleteLater()))
            app.processEvents()
        self.assertEqual(infos, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
