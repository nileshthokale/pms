"""Tests for Point 1: Batch Weighted Average Net Rate.

Runs strictly against isolated temporary SQLite databases via PHARMACY_DB.
Never touches production data/pharmacy.db.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO, pack_factor
from database.sales_dao import SalesDAO
from database.settings_dao import SettingsDAO
from database.stock_reports_dao import StockReportsDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO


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


class TestBatchWeightedAvgNetRate(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("test_wavg_net_rate_")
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
        SettingsDAO.set_gst_on_free_qty(False)

        self.admin = {"id": 1, "username": "admin", "role": auth.ROLE_ADMIN, "is_active": 1}
        self.company_id = CompanyDAO.insert("Acme Pharma", "AP")
        self.unit_id = UnitDAO.insert("Strip")
        self.supplier_id = SupplierDAO.insert(
            "MH Distributor", state="MAHARASHTRA", gstin="27ABCDE1234F1Z5"
        )
        self.customer_id = CustomerDAO.insert("Test Patient")
        self.item_id = ItemDAO.insert(
            item_name="PARA 650",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="5",
            rate=100.0,
            mrp=150.0,
        )

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    def _buy(
        self,
        *,
        voucher_no: str,
        batch_no: str = "B100",
        pay_qty: float = 10.0,
        free_qty: float = 0.0,
        rate: float = 100.0,
        gst_percent: float = 0.0,
        pack_size: str = "10",
        mrp: float = 150.0,
        expiry: str = "2028-12-31",
        voucher_date: str = "2026-04-10",
    ) -> tuple[int, dict]:
        amount = round(pay_qty * rate, 2)
        gst_amount = round(amount * gst_percent / 100.0, 2)
        total_line = round(amount + gst_amount, 2)
        total_packs = pay_qty + free_qty
        purchase_rate = round(total_line / pay_qty, 2) if pay_qty else 0.0
        net_rate = round(total_line / total_packs, 2) if total_packs else 0.0
        item = {
            "item_id": self.item_id,
            "pack_size": pack_size,
            "pay_qty": pay_qty,
            "free_qty": free_qty,
            "batch_no": batch_no,
            "expiry": expiry,
            "rate": rate,
            "mrp": mrp,
            "discount": 0.0,
            "gst_percent": gst_percent,
            "gst_amount": gst_amount,
            "amount": amount,
            "purchase_rate": purchase_rate,
            "net_rate": net_rate,
            "pp": 25.0,
        }
        inv_id = PurchaseDAO.insert_invoice(
            voucher_no=voucher_no,
            voucher_date=voucher_date,
            voucher_time="10:00",
            purchase_type="Credit",
            supplier_id=self.supplier_id,
            invoice_no=f"INV-{voucher_no}",
            invoice_date=voucher_date,
            invoice_net_amount=total_line,
            bill_discount=0.0,
            due_date="2026-05-10",
            total_amount=amount,
            gst_amount=gst_amount,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=round(total_line),
            remarks="",
            items=[item],
        )
        return inv_id, item

    def _edit_purchase(
        self,
        *,
        invoice_id: int,
        voucher_no: str,
        batch_no: str = "B100",
        pay_qty: float = 10.0,
        free_qty: float = 0.0,
        rate: float = 140.0,
        gst_percent: float = 0.0,
        pack_size: str = "10",
        mrp: float = 150.0,
        expiry: str = "2028-12-31",
        voucher_date: str = "2026-04-11",
    ) -> dict:
        amount = round(pay_qty * rate, 2)
        gst_amount = round(amount * gst_percent / 100.0, 2)
        total_line = round(amount + gst_amount, 2)
        total_packs = pay_qty + free_qty
        purchase_rate = round(total_line / pay_qty, 2) if pay_qty else 0.0
        net_rate = round(total_line / total_packs, 2) if total_packs else 0.0
        item = {
            "item_id": self.item_id,
            "pack_size": pack_size,
            "pay_qty": pay_qty,
            "free_qty": free_qty,
            "batch_no": batch_no,
            "expiry": expiry,
            "rate": rate,
            "mrp": mrp,
            "discount": 0.0,
            "gst_percent": gst_percent,
            "gst_amount": gst_amount,
            "amount": amount,
            "purchase_rate": purchase_rate,
            "net_rate": net_rate,
            "pp": 25.0,
        }
        PurchaseDAO.update_invoice(
            invoice_id=invoice_id,
            voucher_no=voucher_no,
            voucher_date=voucher_date,
            voucher_time="11:00",
            purchase_type="Credit",
            supplier_id=self.supplier_id,
            invoice_no=f"INV-{voucher_no}",
            invoice_date=voucher_date,
            invoice_net_amount=total_line,
            bill_discount=0.0,
            due_date="2026-05-11",
            total_amount=amount,
            gst_amount=gst_amount,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=round(total_line),
            remarks="edited",
            items=[item],
        )
        return item

    def _get_batch(self, batch_no: str = "B100") -> dict:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM stock_batches WHERE item_id = ? AND batch_no = ?",
                (self.item_id, batch_no),
            ).fetchone()
            self.assertIsNotNone(row, f"Batch {batch_no} not found")
            return dict(row)
        finally:
            conn.close()

    def _sell_loose(self, batch: dict, loose_qty: float, bill_no: str = "S-001") -> int:
        rate_per_unit = round(batch["mrp"] / pack_factor(batch["pack_size"]), 2)
        amount = round(loose_qty * rate_per_unit, 2)
        return SalesDAO.insert_invoice(
            bill_no=bill_no,
            sale_date="2026-04-10",
            sale_time="12:00",
            sale_type="Cash",
            customer_id=self.customer_id,
            patient_name="Test Patient",
            doctor_id=None,
            discount=0.0,
            paid_amount=amount,
            total_amount=amount,
            round_off=0.0,
            net_amount=amount,
            remarks="",
            items=[{
                "item_id": self.item_id,
                "stock_batch_id": batch["id"],
                "pack_size": batch["pack_size"],
                "location": "",
                "batch_no": batch["batch_no"],
                "expiry": batch["expiry"],
                "mrp": batch["mrp"],
                "sale_qty": loose_qty,
                "discount_amount": 0.0,
                "amount": amount,
            }],
        )

    def test_01_same_batch_weighted_avg_exact(self):
        # Buy 10 packs @ 100 -> 100 loose units, net_rate 100.00
        self._buy(voucher_no="PV-1", pay_qty=10, rate=100.0)
        b = self._get_batch()
        self.assertEqual(b["stock_qty"], 100.0)
        self.assertEqual(b["net_rate"], 100.00)

        # Buy 10 packs same batch @ 120 -> 200 loose units, net_rate 110.00
        self._buy(voucher_no="PV-2", pay_qty=10, rate=120.0)
        b = self._get_batch()
        self.assertEqual(b["stock_qty"], 200.0)
        self.assertEqual(b["net_rate"], 110.00)

        # Stock report reads updated net_rate automatically:
        # 200 loose / 10 pack * 110.00 = 2200.00
        all_stock = StockReportsDAO.get_items_all_stock(include_expired=True)
        row = next(r for r in all_stock if r["batch_no"] == "B100")
        self.assertEqual(row["net_rate"], 110.00)
        self.assertEqual(row["pur_value"], 2200.00)

        comp_stock = StockReportsDAO.get_companywise_item_stock(self.company_id)
        crow = next(r for r in comp_stock if r["batch_no"] == "B100")
        self.assertEqual(crow["net_rate"], 110.00)
        self.assertEqual(crow["pur_value"], 2200.00)

    def test_02_partial_sale_before_second_purchase_preserves_sale(self):
        # Buy 10 packs @ 100 -> 100 loose units
        self._buy(voucher_no="PV-1", pay_qty=10, rate=100.0)
        b0 = self._get_batch()

        # Sell 6 packs = 60 loose units -> 40 loose units (4 packs) left @ 100.00
        sale_id = self._sell_loose(b0, 60.0, bill_no="S-101")
        conn = get_connection()
        try:
            sale_before = dict(
                conn.execute("SELECT * FROM sales_invoices WHERE id = ?", (sale_id,)).fetchone()
            )
            sale_items_before = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM sales_invoice_items WHERE sales_invoice_id = ?", (sale_id,)
                ).fetchall()
            ]
        finally:
            conn.close()

        # Buy 10 packs @ 120 -> (4*100 + 10*120) / 14 = 1600 / 14 = 114.29
        self._buy(voucher_no="PV-2", pay_qty=10, rate=120.0)
        b1 = self._get_batch()
        self.assertEqual(b1["stock_qty"], 140.0)
        self.assertEqual(b1["net_rate"], 114.29)

        # Past sale header and items must be completely untouched
        conn = get_connection()
        try:
            sale_after = dict(
                conn.execute("SELECT * FROM sales_invoices WHERE id = ?", (sale_id,)).fetchone()
            )
            sale_items_after = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM sales_invoice_items WHERE sales_invoice_id = ?", (sale_id,)
                ).fetchall()
            ]
        finally:
            conn.close()
        self.assertEqual(sale_after, sale_before)
        self.assertEqual(sale_items_after, sale_items_before)

    def test_03_edit_second_purchase_no_double_count(self):
        # Buy 10 packs @ 100 -> 100.00
        self._buy(voucher_no="PV-1", pay_qty=10, rate=100.0)
        # Buy 10 packs @ 120 -> 110.00
        inv2_id, _ = self._buy(voucher_no="PV-2", pay_qty=10, rate=120.0)
        self.assertEqual(self._get_batch()["net_rate"], 110.00)

        # Edit PV-2 rate from 120 -> 140 -> (10*100 + 10*140) / 20 = 120.00
        self._edit_purchase(invoice_id=inv2_id, voucher_no="PV-2", pay_qty=10, rate=140.0)
        b = self._get_batch()
        self.assertEqual(b["stock_qty"], 200.0)
        self.assertEqual(b["net_rate"], 120.00)

        # Edit PV-2 again changing both qty and rate: 20 packs @ 150 -> (10*100 + 20*150) / 30 = 133.33
        self._edit_purchase(invoice_id=inv2_id, voucher_no="PV-2", pay_qty=20, rate=150.0)
        b = self._get_batch()
        self.assertEqual(b["stock_qty"], 300.0)
        self.assertEqual(b["net_rate"], 133.33)

    def test_04_edit_only_purchase_and_edit_after_partial_sale(self):
        # Edit the only purchase of a batch (old_stock becomes 0 during reversal)
        inv1_id, _ = self._buy(voucher_no="PV-1", pay_qty=10, rate=100.0)
        self.assertEqual(self._get_batch()["net_rate"], 100.00)
        self._edit_purchase(invoice_id=inv1_id, voucher_no="PV-1", pay_qty=10, rate=135.50)
        b = self._get_batch()
        self.assertEqual(b["stock_qty"], 100.0)
        self.assertEqual(b["net_rate"], 135.50)

        # Now sell 6 packs (4 left @ 135.50), buy 10 @ 100, then edit second purchase to 140
        self._sell_loose(b, 60.0, bill_no="S-201")
        inv2_id, _ = self._buy(voucher_no="PV-2", pay_qty=10, rate=100.0)
        # (4*135.50 + 10*100) / 14 = 1542 / 14 = 110.14
        self.assertEqual(self._get_batch()["net_rate"], 110.14)

        self._edit_purchase(invoice_id=inv2_id, voucher_no="PV-2", pay_qty=10, rate=140.0)
        b2 = self._get_batch()
        self.assertEqual(b2["stock_qty"], 140.0)
        # Expected: (4*135.50 + 10*140) / 14 = 1942 / 14 = 138.71 (within 0.01 rounding)
        self.assertAlmostEqual(b2["net_rate"], 138.71, delta=0.01)

    def test_05_free_qty_first_purchase_unchanged(self):
        # EFEREM SP example: pay 20, free 4, rate 74.64, gst 5% (paid qty only), pack 10
        _, item = self._buy(
            voucher_no="PV-FREE",
            batch_no="BFREE",
            pay_qty=20.0,
            free_qty=4.0,
            rate=74.64,
            gst_percent=5.0,
            pack_size="10",
        )
        self.assertAlmostEqual(item["amount"], 1492.80, places=2)
        self.assertAlmostEqual(item["gst_amount"], 74.64, places=2)
        self.assertAlmostEqual(item["purchase_rate"], 78.37, places=2)
        self.assertAlmostEqual(item["net_rate"], 65.31, places=2)

        b = self._get_batch("BFREE")
        self.assertEqual(b["stock_qty"], 240.0)
        self.assertEqual(b["purchase_rate"], 78.37)
        self.assertEqual(b["net_rate"], 65.31)

    def test_06_sold_out_batch_repurchase_no_zero_div_or_stale_rate(self):
        self._buy(voucher_no="PV-1", pay_qty=5, rate=80.0)
        b0 = self._get_batch()
        self._sell_loose(b0, 50.0, bill_no="S-301")
        self.assertEqual(self._get_batch()["stock_qty"], 0.0)

        # Repurchase when old_stock_qty == 0 -> net_rate = incoming_net_rate exactly
        self._buy(voucher_no="PV-2", pay_qty=8, rate=125.0)
        b1 = self._get_batch()
        self.assertEqual(b1["stock_qty"], 80.0)
        self.assertEqual(b1["net_rate"], 125.00)

    def test_07_delete_second_purchase_restores_net_rate_and_safe_final_delete(self):
        inv1_id, _ = self._buy(voucher_no="PV-1", pay_qty=10, rate=100.0)
        inv2_id, _ = self._buy(voucher_no="PV-2", pay_qty=10, rate=120.0)
        self.assertEqual(self._get_batch()["net_rate"], 110.00)

        # Delete second purchase -> restores stock=100 and net_rate=100.00
        PurchaseDAO.delete_invoice(inv2_id, actor=self.admin)
        b = self._get_batch()
        self.assertEqual(b["stock_qty"], 100.0)
        self.assertEqual(b["net_rate"], 100.00)

        # Delete final purchase -> stock=0, no divide-by-zero, net_rate preserved
        PurchaseDAO.delete_invoice(inv1_id, actor=self.admin)
        b_final = self._get_batch()
        self.assertEqual(b_final["stock_qty"], 0.0)
        self.assertEqual(b_final["net_rate"], 100.00)

    def test_08_two_lines_same_batch_in_single_invoice(self):
        item1 = {
            "item_id": self.item_id, "pack_size": "10", "pay_qty": 10.0, "free_qty": 0.0,
            "batch_no": "BDUP", "expiry": "2028-12-31", "rate": 100.0, "mrp": 150.0,
            "discount": 0.0, "gst_percent": 0.0, "gst_amount": 0.0, "amount": 1000.0,
            "purchase_rate": 100.0, "net_rate": 100.0, "pp": 25.0,
        }
        item2 = {
            "item_id": self.item_id, "pack_size": "10", "pay_qty": 10.0, "free_qty": 0.0,
            "batch_no": "BDUP", "expiry": "2028-12-31", "rate": 120.0, "mrp": 150.0,
            "discount": 0.0, "gst_percent": 0.0, "gst_amount": 0.0, "amount": 1200.0,
            "purchase_rate": 120.0, "net_rate": 120.0, "pp": 25.0,
        }
        inv_id = PurchaseDAO.insert_invoice(
            voucher_no="PV-DUP", voucher_date="2026-04-10", voucher_time="10:00",
            purchase_type="Credit", supplier_id=self.supplier_id, invoice_no="INV-DUP",
            invoice_date="2026-04-10", invoice_net_amount=2200.0, bill_discount=0.0,
            due_date="2026-05-10", total_amount=2200.0, gst_amount=0.0,
            debit_note_amount=0.0, other_amount=0.0, paid_amount=0.0, round_off=0.0,
            net_amount=2200.0, remarks="", items=[item1, item2],
        )
        b = self._get_batch("BDUP")
        self.assertEqual(b["stock_qty"], 200.0)
        self.assertEqual(b["net_rate"], 110.00)

        # Edit line 2 to 140 -> 120.00
        item2_edit = dict(item2, rate=140.0, amount=1400.0, purchase_rate=140.0, net_rate=140.0)
        PurchaseDAO.update_invoice(
            invoice_id=inv_id, voucher_no="PV-DUP", voucher_date="2026-04-10", voucher_time="10:00",
            purchase_type="Credit", supplier_id=self.supplier_id, invoice_no="INV-DUP",
            invoice_date="2026-04-10", invoice_net_amount=2400.0, bill_discount=0.0,
            due_date="2026-05-10", total_amount=2400.0, gst_amount=0.0,
            debit_note_amount=0.0, other_amount=0.0, paid_amount=0.0, round_off=0.0,
            net_amount=2400.0, remarks="", items=[item1, item2_edit],
        )
        b2 = self._get_batch("BDUP")
        self.assertEqual(b2["stock_qty"], 200.0)
        self.assertEqual(b2["net_rate"], 120.00)

    def test_09_different_pack_sizes_unit_consistency(self):
        # First purchase: 10 packs of 10 = 100 loose @ 100/pack (= 10/loose)
        self._buy(voucher_no="PV-P1", batch_no="BPACK", pay_qty=10, rate=100.0, pack_size="10")
        # Second purchase: 5 packs of 20 = 100 loose @ 240/pack (= 12/loose)
        # Blended per loose = (100*10 + 100*12) / 200 = 11/loose -> 110.00 per batch pack of 10
        self._buy(voucher_no="PV-P2", batch_no="BPACK", pay_qty=5, rate=240.0, pack_size="20")
        b = self._get_batch("BPACK")
        self.assertEqual(b["stock_qty"], 200.0)
        self.assertEqual(b["pack_size"], "10")
        self.assertEqual(b["net_rate"], 110.00)


if __name__ == "__main__":
    unittest.main()
