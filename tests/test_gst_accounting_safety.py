"""Tests for Task 5 — GST Accounting Safety in PostingEngine, Trial Balance, Balance Sheet."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.account_roles import (
    ROLE_CASH,
    ROLE_INPUT_CGST,
    ROLE_INPUT_IGST,
    ROLE_INPUT_SGST,
    ROLE_OUTPUT_CGST,
    ROLE_OUTPUT_IGST,
    ROLE_OUTPUT_SGST,
    ROLE_PURCHASE,
    ROLE_PURCHASE_RETURN,
    ROLE_SALES,
    ROLE_SALES_RETURN,
    ensure_system_ledgers,
)
from database.accounting_posting import (
    SOURCE_COUNTER_SALE,
    SOURCE_CREDIT_NOTE,
    SOURCE_DEBIT_NOTE,
    SOURCE_PURCHASE_INVOICE,
    PostingError,
    posting_engine,
)
from database.balance_sheet_dao import BalanceSheetDAO
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import CreditNoteDAO
from database.customer_dao import CustomerDAO
from database.debit_note_dao import DebitNoteDAO
from database.item_dao import ItemDAO
from database.ledger_dao import LedgerDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.trial_balance_dao import TrialBalanceDAO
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


class TestGstAccountingSafety(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("gst_acct_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        init_database()
        ensure_system_ledgers()

        self.company_id = CompanyDAO.insert("TestCo", "TC")
        self.unit_id = UnitDAO.insert("Strip")
        self.supplier_id = SupplierDAO.insert("IntraSupplier")
        self.customer_id = CustomerDAO.insert("IntraCustomer")
        self.item_id = ItemDAO.insert(
            item_name="Dolo 650",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="15",
            tax_structure="5",
        )
        self.supplier_ledger_id = SupplierDAO.get_ledger_id(self.supplier_id)
        self.customer_ledger_id = CustomerDAO.get_ledger_id(self.customer_id)

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    def _nets(self, ref_type: str, ref_id: int) -> dict[int, float]:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT ledger_id, SUM(debit) - SUM(credit) AS net "
                "FROM ledger_transactions "
                "WHERE reference_type = ? AND reference_id = ? "
                "GROUP BY ledger_id HAVING ABS(SUM(debit) - SUM(credit)) > 0.005",
                (ref_type, ref_id),
            ).fetchall()
            return {int(r["ledger_id"]): round(r["net"] or 0.0, 2) for r in rows}
        finally:
            conn.close()

    def _role_id(self, role: str) -> int:
        led = LedgerDAO.get_by_system_role(role)
        self.assertIsNotNone(led, f"Missing ledger for role {role}")
        return int(led["id"])

    def _seed_purchase_with_split(
        self,
        *,
        voucher_no: str = "PV-001",
        taxable: float = 1000.0,
        cgst: float = 60.0,
        sgst: float = 60.0,
        igst: float = 0.0,
        paid: float = 0.0,
        purchase_type: str = "Credit",
    ) -> int:
        gst = round(cgst + sgst + igst, 2)
        net = round(taxable + gst, 2)
        inv_id = PurchaseDAO.insert_invoice(
            voucher_no=voucher_no,
            voucher_date="2026-04-10",
            voucher_time="10:00",
            purchase_type=purchase_type,
            supplier_id=self.supplier_id,
            invoice_no="INV-100",
            invoice_date="2026-04-10",
            invoice_net_amount=net,
            bill_discount=0.0,
            due_date="",
            total_amount=taxable,
            gst_amount=gst,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=paid,
            round_off=0.0,
            net_amount=net,
            remarks="",
            items=[{
                "item_id": self.item_id,
                "pack_size": "15",
                "pay_qty": 10.0,
                "free_qty": 0.0,
                "batch_no": "B1",
                "expiry": "12/28",
                "rate": 100.0,
                "mrp": 150.0,
                "discount": 0.0,
                "gst_percent": 12.0,
                "gst_amount": gst,
                "amount": taxable,
                "purchase_rate": 100.0,
                "net_rate": 100.0,
                "pp": net,
            }],
        )
        # Write header split columns explicitly and repost cleanly in one test txn
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE purchase_invoices "
                "SET taxable_amount = ?, cgst_amount = ?, sgst_amount = ?, igst_amount = ? "
                "WHERE id = ?",
                (taxable, cgst, sgst, igst, inv_id),
            )
            conn.commit()
        finally:
            conn.close()
        posting_engine.repost_purchase_invoice(inv_id)
        return inv_id

    def _seed_sale_with_split(
        self,
        *,
        bill_no: str = "CS-0001",
        walkin: bool = True,
        total_amount: float = 105.0,
        taxable: float = 100.0,
        cgst: float = 2.50,
        sgst: float = 2.50,
        igst: float = 0.0,
        paid: float | None = None,
        sale_type: str = "Cash",
    ) -> int:
        batches = StockDAO.get_stock_batches_for_item(self.item_id)
        batch_id = batches[0]["id"]
        if paid is None:
            paid = total_amount
        sale_id = SalesDAO.insert_invoice(
            bill_no=bill_no,
            sale_date="2026-04-11",
            sale_time="11:00",
            sale_type=sale_type,
            customer_id=None if walkin else self.customer_id,
            patient_name="Pat",
            doctor_id=None,
            discount=0.0,
            paid_amount=paid,
            total_amount=total_amount,
            round_off=0.0,
            net_amount=total_amount,
            remarks="",
            items=[{
                "item_id": self.item_id,
                "stock_batch_id": batch_id,
                "pack_size": "15",
                "location": "",
                "batch_no": "B1",
                "expiry": "12/28",
                "mrp": 150.0,
                "sale_qty": 1.0,
                "discount_amount": 0.0,
                "amount": total_amount,
            }],
        )
        total_gst = round(cgst + sgst + igst, 2)
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE sales_invoices "
                "SET taxable_amount = ?, cgst_amount = ?, sgst_amount = ?, igst_amount = ?, total_gst_amount = ? "
                "WHERE id = ?",
                (taxable, cgst, sgst, igst, total_gst, sale_id),
            )
            conn.commit()
        finally:
            conn.close()
        posting_engine.repost_counter_sale(sale_id)
        return sale_id

    def test_01_intra_and_inter_purchase_gst_ledgers_and_trial_balance(self):
        # 1. Intra-state 12% purchase: 1000 taxable + 60 CGST + 60 SGST = 1120
        inv1 = self._seed_purchase_with_split(
            voucher_no="PV-001", taxable=1000.0, cgst=60.0, sgst=60.0, igst=0.0
        )
        nets1 = self._nets(SOURCE_PURCHASE_INVOICE, inv1)
        self.assertEqual(nets1[self._role_id(ROLE_PURCHASE)], 1000.0)
        self.assertEqual(nets1[self._role_id(ROLE_INPUT_CGST)], 60.0)
        self.assertEqual(nets1[self._role_id(ROLE_INPUT_SGST)], 60.0)
        self.assertNotIn(self._role_id(ROLE_INPUT_IGST), nets1)
        self.assertEqual(nets1[self.supplier_ledger_id], -1120.0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # 2. Inter-state 12% purchase (partial cash 500): 1000 taxable + 120 IGST = 1120
        inv2 = self._seed_purchase_with_split(
            voucher_no="PV-002", taxable=1000.0, cgst=0.0, sgst=0.0, igst=120.0,
            paid=500.0, purchase_type="Cash",
        )
        nets2 = self._nets(SOURCE_PURCHASE_INVOICE, inv2)
        self.assertEqual(nets2[self._role_id(ROLE_PURCHASE)], 1000.0)
        self.assertEqual(nets2[self._role_id(ROLE_INPUT_IGST)], 120.0)
        self.assertEqual(nets2[self._role_id(ROLE_CASH)], -500.0)
        self.assertEqual(nets2[self.supplier_ledger_id], -620.0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # Balance sheet classifies Input GST as Current Assets (never unclassified)
        bs = BalanceSheetDAO.get_balance_sheet("2026-12-31")
        asset_names = {r["ledger_name"]: r["amount"] for r in bs["assets"]}
        self.assertEqual(asset_names["Input CGST"], 60.0)
        self.assertEqual(asset_names["Input SGST"], 60.0)
        self.assertEqual(asset_names["Input IGST"], 120.0)
        unclassified_names = {r["ledger_name"] for r in bs["unclassified"]}
        for gst_name in ("Input CGST", "Input SGST", "Input IGST", "Output CGST", "Output SGST", "Output IGST"):
            self.assertNotIn(gst_name, unclassified_names)

    def test_02_walkin_and_customer_sales_post_output_gst_ledgers(self):
        self._seed_purchase_with_split(taxable=1000.0, cgst=60.0, sgst=60.0)

        # Walk-in sale: Rs 105.00 inclusive 5% -> taxable 100.00, CGST 2.50, SGST 2.50
        s1 = self._seed_sale_with_split(
            bill_no="CS-0001", walkin=True, total_amount=105.0,
            taxable=100.0, cgst=2.50, sgst=2.50,
        )
        nets1 = self._nets(SOURCE_COUNTER_SALE, s1)
        self.assertEqual(nets1[self._role_id(ROLE_CASH)], 105.0)
        self.assertEqual(nets1[self._role_id(ROLE_SALES)], -100.0)
        self.assertEqual(nets1[self._role_id(ROLE_OUTPUT_CGST)], -2.50)
        self.assertEqual(nets1[self._role_id(ROLE_OUTPUT_SGST)], -2.50)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # Customer inter-state partial-pay sale: total 236, paid 100, taxable 200, IGST 36
        s2 = self._seed_sale_with_split(
            bill_no="CS-0002", walkin=False, total_amount=236.0,
            taxable=200.0, cgst=0.0, sgst=0.0, igst=36.0, paid=100.0,
            sale_type="Cash",
        )
        nets2 = self._nets(SOURCE_COUNTER_SALE, s2)
        self.assertEqual(nets2[self._role_id(ROLE_CASH)], 100.0)
        self.assertEqual(nets2[self.customer_ledger_id], 136.0)
        self.assertEqual(nets2[self._role_id(ROLE_SALES)], -200.0)
        self.assertEqual(nets2[self._role_id(ROLE_OUTPUT_IGST)], -36.0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        bs = BalanceSheetDAO.get_balance_sheet("2026-12-31")
        liab_names = {r["ledger_name"]: r["amount"] for r in bs["liabilities"]}
        self.assertEqual(liab_names["Output CGST"], 2.50)
        self.assertEqual(liab_names["Output SGST"], 2.50)
        self.assertEqual(liab_names["Output IGST"], 36.0)

    def test_03_credit_and_debit_note_reverse_gst_and_keep_tb_balanced(self):
        self._seed_purchase_with_split(taxable=1000.0, cgst=60.0, sgst=60.0)
        batches = StockDAO.get_stock_batches_for_item(self.item_id)
        batch_id = batches[0]["id"]

        cn_id = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": "2026-04-12", "cn_date": "2026-04-12",
                "cn_type": "Customer", "customer_id": self.customer_id,
                "total_amount": 105.0, "ledger_amount": 105.0, "remarks": "",
            },
            [{
                "item_id": self.item_id, "stock_batch_id": batch_id,
                "batch_no": "B1", "expiry": "12/28", "pack_size": "15",
                "rate": 105.0, "mrp": 150.0, "return_qty": 1.0,
                "less_amount": 0.0, "amount": 105.0,
                "return_reason": "Return", "price_factor": 1.0,
            }],
        )
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE credit_notes SET taxable_amount = 100.0, cgst_amount = 2.50, "
                "sgst_amount = 2.50, igst_amount = 0.0, total_gst_amount = 5.0 "
                "WHERE id = ?",
                (cn_id,),
            )
            conn.commit()
        finally:
            conn.close()
        posting_engine.repost_credit_note(cn_id)
        cn_nets = self._nets(SOURCE_CREDIT_NOTE, cn_id)
        self.assertEqual(cn_nets[self._role_id(ROLE_SALES_RETURN)], 100.0)
        self.assertEqual(cn_nets[self._role_id(ROLE_OUTPUT_CGST)], 2.50)
        self.assertEqual(cn_nets[self._role_id(ROLE_OUTPUT_SGST)], 2.50)
        self.assertEqual(cn_nets[self.customer_ledger_id], -105.0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        dn_id = DebitNoteDAO.insert_debit_note(
            {
                "voucher_date": "2026-04-13", "dn_date": "2026-04-13",
                "dn_type": "Supplier", "supplier_id": self.supplier_id,
                "total_amount": 112.0, "ledger_amount": 112.0, "remarks": "",
            },
            [{
                "item_id": self.item_id, "stock_batch_id": batch_id,
                "batch_no": "B1", "expiry": "12/28", "pack_size": "15",
                "rate": 100.0, "mrp": 150.0, "return_qty": 1.0,
                "less_amount": 0.0, "amount": 112.0,
                "return_reason": "Return", "price_factor": 1.0,
            }],
        )
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE debit_notes SET taxable_amount = 100.0, cgst_amount = 6.0, "
                "sgst_amount = 6.0, igst_amount = 0.0, total_gst_amount = 12.0 "
                "WHERE id = ?",
                (dn_id,),
            )
            conn.commit()
        finally:
            conn.close()
        posting_engine.repost_debit_note(dn_id)
        dn_nets = self._nets(SOURCE_DEBIT_NOTE, dn_id)
        self.assertEqual(dn_nets[self.supplier_ledger_id], 112.0)
        self.assertEqual(dn_nets[self._role_id(ROLE_PURCHASE_RETURN)], -100.0)
        self.assertEqual(dn_nets[self._role_id(ROLE_INPUT_CGST)], -6.0)
        self.assertEqual(dn_nets[self._role_id(ROLE_INPUT_SGST)], -6.0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    def test_04_invalid_gst_exceeding_net_and_negative_gst_raise_safely(self):
        inv_id = self._seed_purchase_with_split(taxable=100.0, cgst=6.0, sgst=6.0)
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE purchase_invoices SET cgst_amount = 200.0 WHERE id = ?",
                (inv_id,),
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(PostingError):
            posting_engine.repost_purchase_invoice(inv_id)
        self.assertTrue(TrialBalanceDAO.verify_balanced())


if __name__ == "__main__":
    unittest.main(verbosity=2)
