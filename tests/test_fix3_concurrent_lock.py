"""Tests for FIX #3: Optimistic concurrent edit lock (DAO + schema).

Proves:
- sales_invoices and purchase_invoices have `version INTEGER NOT NULL DEFAULT 1`.
- Opening the same bill twice (version=1), saving the first increments to 2,
  and saving the second with expected_version=1 raises ConcurrentEditError
  ("Bill changed by another user, reopen bill") with zero overwrite.
- Same behavior on both SalesDAO and PurchaseDAO.
- Legacy callers passing expected_version=None continue to work and increment version.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.connection import get_connection, init_database
from database.item_dao import ItemDAO
from database.purchase_dao import (
    ConcurrentEditError as PurchaseConcurrentEditError,
    PurchaseDAO,
)
from database.sales_dao import ConcurrentEditError, SalesDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO


class TestFix3ConcurrentEditLock(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="fix3_lock_")
        self._db_path = os.path.join(self._tmpdir, "test_pharmacy.db")
        self._orig_env = {
            k: os.environ.get(k)
            for k in ("PHARMACY_DB", "PHARMACY_TEST_PROTECTED_DB", "PHARMACY_TEST_SAFE_DB")
        }
        prod_db = os.path.abspath(
            os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "data",
                "pharmacy.db",
            )
        )
        os.environ["PHARMACY_DB"] = self._db_path
        os.environ["PHARMACY_TEST_PROTECTED_DB"] = prod_db
        os.environ["PHARMACY_TEST_SAFE_DB"] = self._db_path

        init_database()
        auth.ensure_auth_schema()
        financial_year.ensure_financial_year_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        auth.session.login("admin", "admin-pass-1")
        ensure_system_ledgers()

        unit_id = UnitDAO.insert("TAB")
        self.item_id = ItemDAO.insert(
            item_name="LOCKTEST 500",
            unit_id=unit_id,
            pack_size="10",
            mrp=100.0,
            rate=60.0,
            tax_structure="GST 12%",
        )
        self.supplier_id = SupplierDAO.insert("LOCK PHARMA DIST")

        conn = get_connection()
        try:
            self.batch_id = conn.execute(
                """
                INSERT INTO stock_batches (
                    item_id, batch_no, expiry, pack_size, mrp,
                    purchase_rate, net_rate, stock_qty
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (self.item_id, "LOCKB1", "2028-12-31", "10", 100.0, 60.0, 65.0, 200.0),
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_exception_class_shared(self):
        self.assertIs(ConcurrentEditError, PurchaseConcurrentEditError)
        self.assertTrue(issubclass(ConcurrentEditError, RuntimeError))

    def test_sales_concurrent_edit_blocked_no_overwrite(self):
        sale_date = "2026-12-20"
        inv_id = SalesDAO.insert_invoice(
            bill_no=None,
            sale_date=sale_date,
            sale_time="10:00:00",
            sale_type="Cash",
            customer_id=None,
            patient_name="ORIGINAL PATIENT",
            doctor_id=None,
            discount=0.0,
            paid_amount=100.0,
            total_amount=100.0,
            round_off=0.0,
            net_amount=100.0,
            remarks="initial",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "LOCKB1",
                    "expiry": "2028-12-31",
                    "mrp": 100.0,
                    "sale_qty": 10.0,
                    "discount_amount": 0.0,
                    "amount": 100.0,
                }
            ],
        )

        # Two users open the same bill simultaneously
        open_a = SalesDAO.get_by_id(inv_id)
        open_b = SalesDAO.get_by_id(inv_id)
        self.assertEqual(open_a["version"], 1)
        self.assertEqual(open_b["version"], 1)

        # User A saves first: version 1 -> 2
        SalesDAO.update_invoice(
            invoice_id=inv_id,
            bill_no=open_a["bill_no"],
            sale_date=sale_date,
            sale_time="10:05:00",
            sale_type="Cash",
            customer_id=open_a["customer_id"],
            patient_name="USER A PATIENT",
            doctor_id=None,
            discount=0.0,
            paid_amount=150.0,
            total_amount=150.0,
            round_off=0.0,
            net_amount=150.0,
            remarks="saved by user A",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "LOCKB1",
                    "expiry": "2028-12-31",
                    "mrp": 100.0,
                    "sale_qty": 15.0,
                    "discount_amount": 0.0,
                    "amount": 150.0,
                }
            ],
            expected_version=open_a["version"],
        )

        after_a = SalesDAO.get_by_id(inv_id)
        stock_after_a = SalesDAO.get_batch_by_id(self.batch_id)["stock_qty"]
        self.assertEqual(after_a["version"], 2)
        self.assertEqual(after_a["patient_name"], "USER A PATIENT")
        self.assertEqual(after_a["remarks"], "saved by user A")
        self.assertEqual(float(after_a["net_amount"]), 150.0)
        self.assertEqual(float(stock_after_a), 185.0)

        # User B tries to save stale version 1 -> MUST raise ConcurrentEditError
        with self.assertRaises(ConcurrentEditError) as ctx:
            SalesDAO.update_invoice(
                invoice_id=inv_id,
                bill_no=open_b["bill_no"],
                sale_date=sale_date,
                sale_time="10:06:00",
                sale_type="Cash",
                customer_id=open_b["customer_id"],
                patient_name="USER B OVERWRITE",
                doctor_id=None,
                discount=0.0,
                paid_amount=200.0,
                total_amount=200.0,
                round_off=0.0,
                net_amount=200.0,
                remarks="stale save by user B",
                items=[
                    {
                        "item_id": self.item_id,
                        "stock_batch_id": self.batch_id,
                        "pack_size": "10",
                        "location": "",
                        "batch_no": "LOCKB1",
                        "expiry": "2028-12-31",
                        "mrp": 100.0,
                        "sale_qty": 20.0,
                        "discount_amount": 0.0,
                        "amount": 200.0,
                    }
                ],
                expected_version=open_b["version"],
            )
        self.assertEqual(str(ctx.exception), "Bill changed by another user, reopen bill")

        # Verify User A's edit is 100% intact (zero overwrite)
        still_a = SalesDAO.get_by_id(inv_id)
        still_items = SalesDAO.get_invoice_items(inv_id)
        still_stock = SalesDAO.get_batch_by_id(self.batch_id)["stock_qty"]
        self.assertEqual(still_a["version"], 2)
        self.assertEqual(still_a["patient_name"], "USER A PATIENT")
        self.assertEqual(still_a["remarks"], "saved by user A")
        self.assertEqual(float(still_a["net_amount"]), 150.0)
        self.assertEqual(len(still_items), 1)
        self.assertEqual(float(still_items[0]["sale_qty"]), 15.0)
        self.assertEqual(float(still_stock), 185.0)

        # User B reopens bill (gets version 2) and saves -> version 3
        SalesDAO.update_invoice(
            invoice_id=inv_id,
            bill_no=still_a["bill_no"],
            sale_date=sale_date,
            sale_time="10:10:00",
            sale_type="Cash",
            customer_id=still_a["customer_id"],
            patient_name="USER B AFTER REOPEN",
            doctor_id=None,
            discount=0.0,
            paid_amount=150.0,
            total_amount=150.0,
            round_off=0.0,
            net_amount=150.0,
            remarks="reopened and saved",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "LOCKB1",
                    "expiry": "2028-12-31",
                    "mrp": 100.0,
                    "sale_qty": 15.0,
                    "discount_amount": 0.0,
                    "amount": 150.0,
                }
            ],
            expected_version=still_a["version"],
        )
        self.assertEqual(SalesDAO.get_by_id(inv_id)["version"], 3)

        # expected_version=None still succeeds and increments version -> 4
        SalesDAO.update_invoice(
            invoice_id=inv_id,
            bill_no=still_a["bill_no"],
            sale_date=sale_date,
            sale_time="10:15:00",
            sale_type="Cash",
            customer_id=still_a["customer_id"],
            patient_name="LEGACY CALLER",
            doctor_id=None,
            discount=0.0,
            paid_amount=150.0,
            total_amount=150.0,
            round_off=0.0,
            net_amount=150.0,
            remarks="no version arg",
            items=[
                {
                    "item_id": self.item_id,
                    "stock_batch_id": self.batch_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "LOCKB1",
                    "expiry": "2028-12-31",
                    "mrp": 100.0,
                    "sale_qty": 15.0,
                    "discount_amount": 0.0,
                    "amount": 150.0,
                }
            ],
        )
        self.assertEqual(SalesDAO.get_by_id(inv_id)["version"], 4)

    def test_purchase_concurrent_edit_blocked_no_overwrite(self):
        vdate = "2026-12-20"
        inv_id = PurchaseDAO.insert_invoice(
            voucher_no="PV-LOCK-1",
            voucher_date=vdate,
            voucher_time="09:00:00",
            purchase_type="Credit",
            supplier_id=self.supplier_id,
            invoice_no="SUP-INV-1",
            invoice_date=vdate,
            invoice_net_amount=672.0,
            bill_discount=0.0,
            due_date=vdate,
            total_amount=600.0,
            gst_amount=72.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=672.0,
            remarks="initial purchase",
            items=[
                {
                    "item_id": self.item_id,
                    "pack_size": "10",
                    "pay_qty": 10.0,
                    "free_qty": 0.0,
                    "batch_no": "LOCKB1",
                    "expiry": "2028-12-31",
                    "rate": 60.0,
                    "mrp": 100.0,
                    "discount": 0.0,
                    "gst_percent": 12.0,
                    "gst_amount": 72.0,
                    "amount": 600.0,
                    "purchase_rate": 67.2,
                    "net_rate": 67.2,
                    "pp": 48.81,
                }
            ],
        )

        open_a = PurchaseDAO.get_by_id(inv_id)
        open_b = PurchaseDAO.get_by_id(inv_id)
        self.assertEqual(open_a["version"], 1)
        self.assertEqual(open_b["version"], 1)

        # User A saves first: version 1 -> 2
        PurchaseDAO.update_invoice(
            invoice_id=inv_id,
            voucher_no=open_a["voucher_no"],
            voucher_date=vdate,
            voucher_time="09:05:00",
            purchase_type="Credit",
            supplier_id=self.supplier_id,
            invoice_no="SUP-INV-1A",
            invoice_date=vdate,
            invoice_net_amount=1008.0,
            bill_discount=0.0,
            due_date=vdate,
            total_amount=900.0,
            gst_amount=108.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=1008.0,
            remarks="saved by user A",
            items=[
                {
                    "item_id": self.item_id,
                    "pack_size": "10",
                    "pay_qty": 15.0,
                    "free_qty": 0.0,
                    "batch_no": "LOCKB1",
                    "expiry": "2028-12-31",
                    "rate": 60.0,
                    "mrp": 100.0,
                    "discount": 0.0,
                    "gst_percent": 12.0,
                    "gst_amount": 108.0,
                    "amount": 900.0,
                    "purchase_rate": 67.2,
                    "net_rate": 67.2,
                    "pp": 48.81,
                }
            ],
            expected_version=open_a["version"],
        )

        after_a = PurchaseDAO.get_by_id(inv_id)
        stock_after_a = SalesDAO.get_batch_by_id(self.batch_id)["stock_qty"]
        self.assertEqual(after_a["version"], 2)
        self.assertEqual(after_a["invoice_no"], "SUP-INV-1A")
        self.assertEqual(after_a["remarks"], "saved by user A")
        self.assertEqual(float(after_a["net_amount"]), 1008.0)
        self.assertEqual(float(stock_after_a), 350.0)

        # User B tries to save stale version 1 -> MUST raise ConcurrentEditError
        with self.assertRaises(PurchaseConcurrentEditError) as ctx:
            PurchaseDAO.update_invoice(
                invoice_id=inv_id,
                voucher_no=open_b["voucher_no"],
                voucher_date=vdate,
                voucher_time="09:06:00",
                purchase_type="Credit",
                supplier_id=self.supplier_id,
                invoice_no="SUP-INV-1B-OVERWRITE",
                invoice_date=vdate,
                invoice_net_amount=1344.0,
                bill_discount=0.0,
                due_date=vdate,
                total_amount=1200.0,
                gst_amount=144.0,
                debit_note_amount=0.0,
                other_amount=0.0,
                paid_amount=0.0,
                round_off=0.0,
                net_amount=1344.0,
                remarks="stale save by user B",
                items=[
                    {
                        "item_id": self.item_id,
                        "pack_size": "10",
                        "pay_qty": 20.0,
                        "free_qty": 0.0,
                        "batch_no": "LOCKB1",
                        "expiry": "2028-12-31",
                        "rate": 60.0,
                        "mrp": 100.0,
                        "discount": 0.0,
                        "gst_percent": 12.0,
                        "gst_amount": 144.0,
                        "amount": 1200.0,
                        "purchase_rate": 67.2,
                        "net_rate": 67.2,
                        "pp": 48.81,
                    }
                ],
                expected_version=open_b["version"],
            )
        self.assertEqual(str(ctx.exception), "Bill changed by another user, reopen bill")

        # Verify User A's edit is 100% intact (zero overwrite)
        still_a = PurchaseDAO.get_by_id(inv_id)
        still_items = PurchaseDAO.get_invoice_items(inv_id)
        still_stock = SalesDAO.get_batch_by_id(self.batch_id)["stock_qty"]
        self.assertEqual(still_a["version"], 2)
        self.assertEqual(still_a["invoice_no"], "SUP-INV-1A")
        self.assertEqual(still_a["remarks"], "saved by user A")
        self.assertEqual(float(still_a["net_amount"]), 1008.0)
        self.assertEqual(len(still_items), 1)
        self.assertEqual(float(still_items[0]["pay_qty"]), 15.0)
        self.assertEqual(float(still_stock), 350.0)

        # Missing invoice with expected_version raises ConcurrentEditError
        with self.assertRaises(ConcurrentEditError):
            SalesDAO.update_invoice(
                invoice_id=999999,
                bill_no="",
                sale_date=vdate,
                sale_time="10:00:00",
                sale_type="Cash",
                customer_id=None,
                patient_name="NOPE",
                doctor_id=None,
                discount=0.0,
                paid_amount=0.0,
                total_amount=0.0,
                round_off=0.0,
                net_amount=0.0,
                remarks="",
                items=[],
                expected_version=1,
            )
        with self.assertRaises(PurchaseConcurrentEditError):
            PurchaseDAO.update_invoice(
                invoice_id=999999,
                voucher_no="MISSING",
                voucher_date=vdate,
                voucher_time="10:00:00",
                purchase_type="Credit",
                supplier_id=self.supplier_id,
                invoice_no="",
                invoice_date=vdate,
                invoice_net_amount=0.0,
                bill_discount=0.0,
                due_date=vdate,
                total_amount=0.0,
                gst_amount=0.0,
                debit_note_amount=0.0,
                other_amount=0.0,
                paid_amount=0.0,
                round_off=0.0,
                net_amount=0.0,
                remarks="",
                items=[],
                expected_version=1,
            )


if __name__ == "__main__":
    unittest.main()
