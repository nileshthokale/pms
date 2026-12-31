"""Tests for FIX #6: Cost snapshot on sales_invoice_items.

Proves:
- sales_invoice_items has cost_net_rate & cost_purchase_rate columns.
- Existing NULL rows are backfilled ONCE from stock_batches (tested on a
  throwaway copy of the backup DB when available).
- New sales snapshot cost_net_rate (65.0) and cost_purchase_rate (60.0) from
  the target stock_batches row at save time.
- Editing live stock_batches to 95.0 / 90.0 does NOT shift:
  * Reopened bill line net_rate / purchase_rate / Yours profit
  * Daily Profit Itemwise report
  * Daily Profit Cost Calculation report (fallback path)
  * Doctorwise Item Sale report
- Editing an existing bill with unchanged batch preserves snapshot;
  changing batch or adding a new line snapshots current live batch rates.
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
from database.connection import (
    backfill_sales_item_cost_snapshots,
    get_connection,
    init_database,
)
from database.doctor_dao import DoctorDAO
from database.doctor_reports_dao import DoctorReportsDAO
from database.item_dao import ItemDAO
from database.sales_dao import SalesDAO
from database.sales_reports_dao import SalesReportsDAO
from database.unit_dao import UnitDAO


_BACKUP_DB_CANDIDATES = (
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "backups",
        "pharmacy_pre_fix4_20261231_113912.db",
    ),
    r"C:\Users\Nilesh\OneDrive\Desktop\Pharmacy Management System\backups\pharmacy_pre_fix4_20261231_113912.db",
)


def _find_backup_db() -> str | None:
    for path in _BACKUP_DB_CANDIDATES:
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
    return None


class TestFix6CostSnapshot(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="fix6_cost_snap_")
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

    def tearDown(self):
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _seed_item_and_batches(self):
        unit_id = UnitDAO.insert("STRIP")
        doc_id = DoctorDAO.insert("DR. SNAP TEST", city="RAHURI", specialty="GEN")
        item_id = ItemDAO.insert(
            item_name="SNAPMOX 500",
            unit_id=unit_id,
            pack_size="10",
            mrp=100.0,
            rate=60.0,
        )
        conn = get_connection()
        try:
            b1 = conn.execute(
                """
                INSERT INTO stock_batches (
                    item_id, batch_no, expiry, pack_size, mrp,
                    purchase_rate, net_rate, stock_qty
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (item_id, "SNAPB1", "2028-12-31", "10", 100.0, 60.0, 65.0, 100.0),
            ).lastrowid
            b2 = conn.execute(
                """
                INSERT INTO stock_batches (
                    item_id, batch_no, expiry, pack_size, mrp,
                    purchase_rate, net_rate, stock_qty
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (item_id, "SNAPB2", "2029-06-30", "10", 120.0, 80.0, 85.0, 100.0),
            ).lastrowid
            conn.commit()
        finally:
            conn.close()
        return doc_id, item_id, b1, b2

    def test_snapshot_immutable_after_batch_rate_change(self):
        doc_id, item_id, batch_id, batch2_id = self._seed_item_and_batches()
        sale_date = "2026-12-15"

        inv_id = SalesDAO.insert_invoice(
            bill_no=None,
            sale_date=sale_date,
            sale_time="10:30:00",
            sale_type="Cash",
            customer_id=None,
            patient_name="RAJESH PATIL",
            doctor_id=doc_id,
            discount=0.0,
            paid_amount=100.0,
            total_amount=100.0,
            round_off=0.0,
            net_amount=100.0,
            remarks="initial sale",
            items=[
                {
                    "item_id": item_id,
                    "stock_batch_id": batch_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "SNAPB1",
                    "expiry": "2028-12-31",
                    "mrp": 100.0,
                    "sale_qty": 10.0,
                    "discount_amount": 0.0,
                    "amount": 100.0,
                }
            ],
        )

        # Verify raw DB columns were snapshotted at save time
        conn = get_connection()
        try:
            raw = conn.execute(
                "SELECT cost_net_rate, cost_purchase_rate FROM sales_invoice_items WHERE sales_invoice_id = ?",
                (inv_id,),
            ).fetchone()
            self.assertEqual(float(raw["cost_net_rate"]), 65.0)
            self.assertEqual(float(raw["cost_purchase_rate"]), 60.0)
        finally:
            conn.close()

        # Baseline reads before changing stock_batches
        items_before = SalesDAO.get_invoice_items(inv_id)
        self.assertEqual(len(items_before), 1)
        self.assertEqual(float(items_before[0]["net_rate"]), 65.0)
        self.assertEqual(float(items_before[0]["purchase_rate"]), 60.0)
        self.assertEqual(float(items_before[0]["cost_net_rate"]), 65.0)
        self.assertEqual(float(items_before[0]["cost_purchase_rate"]), 60.0)
        yours_before = round(float(items_before[0]["amount"]) - float(items_before[0]["net_rate"]), 2)
        self.assertEqual(yours_before, 35.0)

        dpi_before = SalesReportsDAO.get_daily_profit_itemwise(sale_date, sale_date)
        dpc_before = SalesReportsDAO.get_daily_profit_cost_calculation(sale_date, sale_date)
        doc_before = DoctorReportsDAO.get_doctorwise_item_sale(sale_date, sale_date, doc_id)

        self.assertEqual(dpi_before["rows"][0]["purchase"], 60.0)
        self.assertEqual(dpi_before["rows"][0]["net_profit"], 40.0)
        self.assertEqual(dpc_before["rows"][0]["total_purchase_cost"], 65.0)
        self.assertEqual(dpc_before["rows"][0]["total_profit"], 35.0)
        self.assertEqual(doc_before["rows"][0]["purchase"], 65.0)
        self.assertEqual(doc_before["rows"][0]["net_profit"], 35.0)

        # Mutate live stock_batches cost from 65/60 -> 95/90
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE stock_batches SET net_rate = 95.0, purchase_rate = 90.0 WHERE id = ?",
                (batch_id,),
            )
            conn.commit()
        finally:
            conn.close()

        # Reopened bill and ALL profit reports must remain unchanged!
        items_after = SalesDAO.get_invoice_items(inv_id)
        self.assertEqual(float(items_after[0]["net_rate"]), 65.0)
        self.assertEqual(float(items_after[0]["purchase_rate"]), 60.0)
        yours_after = round(float(items_after[0]["amount"]) - float(items_after[0]["net_rate"]), 2)
        self.assertEqual(yours_after, 35.0)

        dpi_after = SalesReportsDAO.get_daily_profit_itemwise(sale_date, sale_date)
        dpc_after = SalesReportsDAO.get_daily_profit_cost_calculation(sale_date, sale_date)
        doc_after = DoctorReportsDAO.get_doctorwise_item_sale(sale_date, sale_date, doc_id)

        self.assertEqual(dpi_after["rows"][0]["purchase"], 60.0)
        self.assertEqual(dpi_after["rows"][0]["net_profit"], 40.0)
        self.assertEqual(dpc_after["rows"][0]["total_purchase_cost"], 65.0)
        self.assertEqual(dpc_after["rows"][0]["total_profit"], 35.0)
        self.assertEqual(doc_after["rows"][0]["purchase"], 65.0)
        self.assertEqual(doc_after["rows"][0]["net_profit"], 35.0)

        # Editing the existing bill (unchanged batch, caller omits cost fields) preserves snapshot
        inv = SalesDAO.get_by_id(inv_id)
        SalesDAO.update_invoice(
            invoice_id=inv_id,
            bill_no=inv["bill_no"],
            sale_date=sale_date,
            sale_time="10:35:00",
            sale_type="Cash",
            customer_id=inv["customer_id"],
            patient_name="RAJESH PATIL",
            doctor_id=doc_id,
            discount=0.0,
            paid_amount=100.0,
            total_amount=100.0,
            round_off=0.0,
            net_amount=100.0,
            remarks="edited remarks only",
            items=[
                {
                    "item_id": item_id,
                    "stock_batch_id": batch_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "SNAPB1",
                    "expiry": "2028-12-31",
                    "mrp": 100.0,
                    "sale_qty": 10.0,
                    "discount_amount": 0.0,
                    "amount": 100.0,
                }
            ],
            expected_version=inv["version"],
        )
        items_edited = SalesDAO.get_invoice_items(inv_id)
        self.assertEqual(float(items_edited[0]["cost_net_rate"]), 65.0)
        self.assertEqual(float(items_edited[0]["cost_purchase_rate"]), 60.0)

        # Adding a new line (batch2) AND switching batch1 line snapshots live rates
        inv = SalesDAO.get_by_id(inv_id)
        SalesDAO.update_invoice(
            invoice_id=inv_id,
            bill_no=inv["bill_no"],
            sale_date=sale_date,
            sale_time="10:40:00",
            sale_type="Cash",
            customer_id=inv["customer_id"],
            patient_name="RAJESH PATIL",
            doctor_id=doc_id,
            discount=0.0,
            paid_amount=220.0,
            total_amount=220.0,
            round_off=0.0,
            net_amount=220.0,
            remarks="added second line",
            items=[
                {
                    "item_id": item_id,
                    "stock_batch_id": batch_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "SNAPB1",
                    "expiry": "2028-12-31",
                    "mrp": 100.0,
                    "sale_qty": 10.0,
                    "discount_amount": 0.0,
                    "amount": 100.0,
                    "cost_net_rate": 65.0,
                    "cost_purchase_rate": 60.0,
                },
                {
                    "item_id": item_id,
                    "stock_batch_id": batch2_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "SNAPB2",
                    "expiry": "2029-06-30",
                    "mrp": 120.0,
                    "sale_qty": 10.0,
                    "discount_amount": 0.0,
                    "amount": 120.0,
                },
            ],
            expected_version=inv["version"],
        )
        items_two = SalesDAO.get_invoice_items(inv_id)
        self.assertEqual(len(items_two), 2)
        self.assertEqual(float(items_two[0]["cost_net_rate"]), 65.0)
        self.assertEqual(float(items_two[0]["cost_purchase_rate"]), 60.0)
        self.assertEqual(float(items_two[1]["cost_net_rate"]), 85.0)
        self.assertEqual(float(items_two[1]["cost_purchase_rate"]), 80.0)

        # New sale on batch1 gets live rate 95/90
        inv2_id = SalesDAO.insert_invoice(
            bill_no=None,
            sale_date=sale_date,
            sale_time="11:00:00",
            sale_type="Cash",
            customer_id=None,
            patient_name="SECOND PATIENT",
            doctor_id=doc_id,
            discount=0.0,
            paid_amount=100.0,
            total_amount=100.0,
            round_off=0.0,
            net_amount=100.0,
            remarks="new sale at 95",
            items=[
                {
                    "item_id": item_id,
                    "stock_batch_id": batch_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "SNAPB1",
                    "expiry": "2028-12-31",
                    "mrp": 100.0,
                    "sale_qty": 10.0,
                    "discount_amount": 0.0,
                    "amount": 100.0,
                }
            ],
        )
        inv2_items = SalesDAO.get_invoice_items(inv2_id)
        self.assertEqual(float(inv2_items[0]["cost_net_rate"]), 95.0)
        self.assertEqual(float(inv2_items[0]["cost_purchase_rate"]), 90.0)

        # Historical first sale STILL untouched!
        inv1_items_final = SalesDAO.get_invoice_items(inv_id)
        self.assertEqual(float(inv1_items_final[0]["net_rate"]), 65.0)
        self.assertEqual(float(inv1_items_final[0]["purchase_rate"]), 60.0)

    def test_null_snapshot_coalesce_fallback(self):
        doc_id, item_id, batch_id, _ = self._seed_item_and_batches()
        sale_date = "2026-12-16"
        inv_id = SalesDAO.insert_invoice(
            bill_no=None,
            sale_date=sale_date,
            sale_time="12:00:00",
            sale_type="Cash",
            customer_id=None,
            patient_name="LEGACY NULL ROW",
            doctor_id=doc_id,
            discount=0.0,
            paid_amount=100.0,
            total_amount=100.0,
            round_off=0.0,
            net_amount=100.0,
            remarks="",
            items=[
                {
                    "item_id": item_id,
                    "stock_batch_id": batch_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "SNAPB1",
                    "expiry": "2028-12-31",
                    "mrp": 100.0,
                    "sale_qty": 10.0,
                    "discount_amount": 0.0,
                    "amount": 100.0,
                }
            ],
        )
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE sales_invoice_items SET cost_net_rate = NULL, cost_purchase_rate = NULL WHERE sales_invoice_id = ?",
                (inv_id,),
            )
            conn.commit()
        finally:
            conn.close()

        items = SalesDAO.get_invoice_items(inv_id)
        self.assertIsNone(items[0]["cost_net_rate"])
        self.assertEqual(float(items[0]["net_rate"]), 65.0)
        self.assertEqual(float(items[0]["purchase_rate"]), 60.0)

        dpi = SalesReportsDAO.get_daily_profit_itemwise(sale_date, sale_date)
        doc = DoctorReportsDAO.get_doctorwise_item_sale(sale_date, sale_date, doc_id)
        self.assertEqual(dpi["rows"][0]["purchase"], 60.0)
        self.assertEqual(doc["rows"][0]["purchase"], 65.0)

    def test_backfill_on_backup_db_copy(self):
        backup_src = _find_backup_db()
        if not backup_src:
            self.skipTest("Backup DB not available in this environment")

        copy_path = os.path.join(self._tmpdir, "backup_copy.db")
        shutil.copy2(backup_src, copy_path)
        os.environ["PHARMACY_DB"] = copy_path

        init_database()

        conn = get_connection()
        try:
            cols = {
                r[1]
                for r in conn.execute("PRAGMA table_info(sales_invoice_items)").fetchall()
            }
            self.assertIn("cost_net_rate", cols)
            self.assertIn("cost_purchase_rate", cols)

            si_cols = {
                r[1]
                for r in conn.execute("PRAGMA table_info(sales_invoices)").fetchall()
            }
            pi_cols = {
                r[1]
                for r in conn.execute("PRAGMA table_info(purchase_invoices)").fetchall()
            }
            self.assertIn("version", si_cols)
            self.assertIn("version", pi_cols)

            total_rows = conn.execute("SELECT COUNT(*) FROM sales_invoice_items").fetchone()[0]
            backfilled_rows = conn.execute(
                "SELECT COUNT(*) FROM sales_invoice_items WHERE cost_net_rate IS NOT NULL OR cost_purchase_rate IS NOT NULL"
            ).fetchone()[0]
            eligible_rows = conn.execute(
                """
                SELECT COUNT(*) FROM sales_invoice_items sii
                JOIN stock_batches sb ON sb.id = sii.stock_batch_id
                WHERE sb.net_rate IS NOT NULL OR sb.purchase_rate IS NOT NULL
                """
            ).fetchone()[0]
            self.assertEqual(backfilled_rows, eligible_rows)
            self.assertGreater(total_rows, 0)

            # Second run must backfill 0 rows (idempotent)
            second_count = backfill_sales_item_cost_snapshots(conn)
            self.assertEqual(second_count, 0)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
