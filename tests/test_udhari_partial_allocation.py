"""Comprehensive unit, accounting, print, and UI tests for Part-2 Item 6:
Udhari Partial Payment Allocation (FIFO & Manual) & Customer Advance.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from PySide6.QtWidgets import QApplication

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.customer_receipt_dao import CustomerReceiptDAO
from database.document_printing import (
    _receipt_data,
    generate_customer_receipt,
    preview_document,
)
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.trial_balance_dao import TrialBalanceDAO
from screens.customer_receipt import CustomerReceiptPage, _CustomerReceiptEntryDialog


class _UdhariBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        fd, self._db_path = tempfile.mkstemp(prefix="pharmacy_udhari_", suffix=".db")
        os.close(fd)
        self._orig_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self._db_path

        init_database()
        auth.ensure_auth_schema()
        financial_year.ensure_financial_year_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        auth.session.login("admin", "admin-pass-1")
        ensure_system_ledgers()

        conn = get_connection()
        try:
            unit_id = conn.execute("INSERT INTO units (unit_name) VALUES ('STRIP')").lastrowid
            comp_id = conn.execute(
                "INSERT INTO companies (company_name, short_name) VALUES ('Udhari Pharma', 'UP')"
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

        self.supplier_id = SupplierDAO.insert("Udhari Supplier")
        self.customer_id = CustomerDAO.insert("RAMESH SHARMA", contact_no="9876543210")
        self.customer2_id = CustomerDAO.insert("SURESH VERMA", contact_no="9876543211")
        self.item_id = ItemDAO.insert(
            item_name="UDHARI TAB",
            unit_id=unit_id,
            company_id=comp_id,
            pack_size="10",
            tax_structure="GST 0%",
            mrp=100.0,
            rate=60.0,
        )
        PurchaseDAO.insert_invoice(
            voucher_no="PV-UD-01",
            voucher_date="2026-04-01",
            voucher_time="09:00",
            purchase_type="Cash",
            supplier_id=self.supplier_id,
            invoice_no="SUP-UD-01",
            invoice_date="2026-04-01",
            invoice_net_amount=6000.0,
            bill_discount=0.0,
            due_date="",
            total_amount=6000.0,
            gst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=6000.0,
            round_off=0.0,
            net_amount=6000.0,
            remarks="Opening stock",
            items=[{
                "item_id": self.item_id,
                "pack_size": "10",
                "pay_qty": 100,
                "free_qty": 0,
                "batch_no": "UD-B1",
                "expiry": "12/28",
                "rate": 60.0,
                "mrp": 100.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 6000.0,
                "purchase_rate": 60.0,
                "net_rate": 60.0,
                "pp": 60.0,
            }],
        )
        batches = StockDAO.get_stock_batches_for_item(self.item_id)
        self.batch_id = batches[0]["id"]
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self):
        auth.session.logout()
        if self._orig_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self._orig_db
        try:
            if os.path.exists(self._db_path):
                os.remove(self._db_path)
        except OSError:
            pass

    def _make_credit_bill(
        self,
        bill_no: str,
        sale_date: str,
        amount: float,
        customer_id: int | None = None,
        *,
        cash_amount: float | None = None,
        upi_amount: float | None = None,
        card_amount: float | None = None,
        credit_amount: float | None = None,
    ) -> int:
        qty = amount / 100.0
        paid = 0.0
        sale_type = "Credit"
        if any(v is not None for v in (cash_amount, upi_amount, card_amount, credit_amount)):
            paid = (cash_amount or 0.0) + (upi_amount or 0.0) + (card_amount or 0.0)
            sale_type = "Split"
        return SalesDAO.insert_invoice(
            bill_no=bill_no,
            sale_date=sale_date,
            sale_time="10:00",
            sale_type=sale_type,
            customer_id=customer_id or self.customer_id,
            patient_name="Patient",
            doctor_id=None,
            discount=0.0,
            paid_amount=paid,
            total_amount=amount,
            round_off=0.0,
            net_amount=amount,
            remarks="",
            items=[{
                "item_id": self.item_id,
                "stock_batch_id": self.batch_id,
                "pack_size": "10",
                "location": "",
                "batch_no": "UD-B1",
                "expiry": "12/28",
                "mrp": 100.0,
                "sale_qty": qty,
                "discount_amount": 0.0,
                "amount": amount,
            }],
            cash_amount=cash_amount,
            upi_amount=upi_amount,
            card_amount=card_amount,
            credit_amount=credit_amount,
        )

    def _assert_trial_balance_balanced(self):
        tb = TrialBalanceDAO.get_totals()
        self.assertTrue(
            tb["balanced"],
            f"Trial Balance unbalanced! Dr={tb['total_debit']}, Cr={tb['total_credit']}, diff={tb['difference']}",
        )


class TestFIFOAllocation(_UdhariBase):
    def test_fifo_default_three_bills_partial_receipt(self):
        b1 = self._make_credit_bill("UB-001", "2026-04-02", 500.0)
        b2 = self._make_credit_bill("UB-002", "2026-04-05", 400.0)
        b3 = self._make_credit_bill("UB-003", "2026-04-08", 300.0)

        rc_id = CustomerReceiptDAO.insert_receipt({
            "receipt_date": "2026-04-10",
            "receipt_time": "12:00",
            "customer_id": self.customer_id,
            "receipt_mode": "Cash",
            "amount": 750.0,
            "reference_no": "FIFO-1",
            "remarks": "Partial FIFO receipt",
        })

        allocs = CustomerReceiptDAO.get_receipt_allocations(rc_id)
        by_bill = {a["sales_invoice_id"]: a for a in allocs}

        self.assertEqual(set(by_bill.keys()), {b1, b2})
        self.assertAlmostEqual(by_bill[b1]["allocated_amount"], 500.0, places=2)
        self.assertAlmostEqual(by_bill[b1]["bill_due"], 500.0, places=2)
        self.assertAlmostEqual(by_bill[b1]["balance_left"], 0.0, places=2)

        self.assertAlmostEqual(by_bill[b2]["allocated_amount"], 250.0, places=2)
        self.assertAlmostEqual(by_bill[b2]["bill_due"], 400.0, places=2)
        self.assertAlmostEqual(by_bill[b2]["balance_left"], 150.0, places=2)

        outstanding = CustomerReceiptDAO.get_outstanding_bills(self.customer_id)
        out_map = {b["id"]: b["outstanding_balance"] for b in outstanding}
        self.assertNotIn(b1, out_map)
        self.assertAlmostEqual(out_map[b2], 150.0, places=2)
        self.assertAlmostEqual(out_map[b3], 300.0, places=2)

        rc = CustomerReceiptDAO.get_by_id(rc_id)
        self.assertAlmostEqual(rc["advance_amount"], 0.0, places=2)
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_available_advance(self.customer_id), 0.0, places=2)

        # Ledger balance = (500 + 400 + 300) - 750 = 450
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_balance(self.customer_id), 450.0, places=2)
        self._assert_trial_balance_balanced()


class TestManualAllocation(_UdhariBase):
    def test_manual_allocation_custom_bills(self):
        b1 = self._make_credit_bill("MB-001", "2026-04-02", 500.0)
        b2 = self._make_credit_bill("MB-002", "2026-04-05", 400.0)
        b3 = self._make_credit_bill("MB-003", "2026-04-08", 300.0)

        rc_id = CustomerReceiptDAO.insert_receipt(
            {
                "receipt_date": "2026-04-10",
                "receipt_time": "14:00",
                "customer_id": self.customer_id,
                "receipt_mode": "UPI",
                "amount": 750.0,
                "reference_no": "MAN-1",
                "remarks": "Manual pick bill 3 + bill 1",
            },
            allocations=[
                {"sales_invoice_id": b3, "allocated_amount": 300.0},
                {"sales_invoice_id": b1, "allocated_amount": 450.0},
            ],
        )

        allocs = CustomerReceiptDAO.get_receipt_allocations(rc_id)
        by_bill = {a["sales_invoice_id"]: a for a in allocs}
        self.assertEqual(set(by_bill.keys()), {b1, b3})
        self.assertAlmostEqual(by_bill[b3]["allocated_amount"], 300.0, places=2)
        self.assertAlmostEqual(by_bill[b3]["balance_left"], 0.0, places=2)
        self.assertAlmostEqual(by_bill[b1]["allocated_amount"], 450.0, places=2)
        self.assertAlmostEqual(by_bill[b1]["balance_left"], 50.0, places=2)

        outstanding = CustomerReceiptDAO.get_outstanding_bills(self.customer_id)
        out_map = {b["id"]: b["outstanding_balance"] for b in outstanding}
        self.assertAlmostEqual(out_map[b1], 50.0, places=2)
        self.assertAlmostEqual(out_map[b2], 400.0, places=2)
        self.assertNotIn(b3, out_map)

        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_balance(self.customer_id), 450.0, places=2)
        self._assert_trial_balance_balanced()

    def test_manual_validation_rejects_invalid_allocations(self):
        b1 = self._make_credit_bill("VB-001", "2026-04-02", 500.0)
        b_other = self._make_credit_bill("VB-OTH", "2026-04-02", 300.0, customer_id=self.customer2_id)

        base_hdr = {
            "receipt_date": "2026-04-10",
            "receipt_time": "10:00",
            "customer_id": self.customer_id,
            "receipt_mode": "Cash",
            "amount": 400.0,
            "reference_no": "",
            "remarks": "",
        }

        # Over receipt amount (even though bill due is 500)
        with self.assertRaises(ValueError):
            CustomerReceiptDAO.insert_receipt(
                base_hdr,
                allocations=[{"sales_invoice_id": b1, "allocated_amount": 450.0}],
            )

        # Over bill due
        with self.assertRaises(ValueError):
            CustomerReceiptDAO.insert_receipt(
                dict(base_hdr, amount=600.0),
                allocations=[{"sales_invoice_id": b1, "allocated_amount": 550.0}],
            )

        # Duplicate bill rows whose sum exceeds due
        with self.assertRaises(ValueError):
            CustomerReceiptDAO.insert_receipt(
                dict(base_hdr, amount=600.0),
                allocations=[
                    {"sales_invoice_id": b1, "allocated_amount": 300.0},
                    {"sales_invoice_id": b1, "allocated_amount": 250.0},
                ],
            )

        # Negative allocation
        with self.assertRaises(ValueError):
            CustomerReceiptDAO.insert_receipt(
                base_hdr,
                allocations=[{"sales_invoice_id": b1, "allocated_amount": -10.0}],
            )

        # Foreign customer's bill
        with self.assertRaises(ValueError):
            CustomerReceiptDAO.insert_receipt(
                base_hdr,
                allocations=[{"sales_invoice_id": b_other, "allocated_amount": 100.0}],
            )

        self.assertEqual(len(CustomerReceiptDAO.get_all()), 0)
        self._assert_trial_balance_balanced()


class TestSplitPaymentAndLegacyCompatibility(_UdhariBase):
    def test_split_bill_uses_credit_amount_not_net_amount(self):
        # ₹1000 bill: Cash ₹300 + UPI ₹200 + Credit ₹500
        split_id = self._make_credit_bill(
            "SP-001", "2026-04-03", 1000.0,
            cash_amount=300.0, upi_amount=200.0, card_amount=0.0, credit_amount=500.0,
        )
        # Fully-paid split bill: Cash ₹400 + UPI ₹200 + Credit ₹0 (must NOT appear!)
        self._make_credit_bill(
            "SP-PAID", "2026-04-04", 600.0,
            cash_amount=400.0, upi_amount=200.0, card_amount=0.0, credit_amount=0.0,
        )

        # Legacy bill with NULL split columns: net=500, paid=200 -> due=300
        conn = get_connection()
        try:
            legacy_id = conn.execute(
                """INSERT INTO sales_invoices
                   (bill_no, sale_date, sale_time, sale_type, customer_id,
                    patient_name, discount, paid_amount, total_amount, round_off,
                    cash_amount, upi_amount, card_amount, credit_amount, net_amount, remarks)
                   VALUES ('LEG-001', '2026-04-01', '09:00', 'Credit', ?,
                           'Legacy', 0, 200.0, 500.0, 0,
                           NULL, NULL, NULL, NULL, 500.0, 'legacy')""",
                (self.customer_id,),
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

        outstanding = CustomerReceiptDAO.get_outstanding_bills(self.customer_id)
        out_map = {b["id"]: b for b in outstanding}
        self.assertEqual(set(out_map.keys()), {legacy_id, split_id})
        self.assertAlmostEqual(out_map[legacy_id]["outstanding_balance"], 300.0, places=2)
        self.assertAlmostEqual(out_map[split_id]["outstanding_balance"], 500.0, places=2)
        self.assertAlmostEqual(out_map[split_id]["credit_amount"], 500.0, places=2)

        # Receive ₹800 -> clears legacy ₹300 + split ₹500 (NOT ₹1000!)
        CustomerReceiptDAO.insert_receipt({
            "receipt_date": "2026-04-10",
            "receipt_time": "11:00",
            "customer_id": self.customer_id,
            "receipt_mode": "Bank",
            "amount": 800.0,
            "reference_no": "SP-CLR",
            "remarks": "",
        })
        self.assertEqual(CustomerReceiptDAO.get_outstanding_bills(self.customer_id), [])
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_available_advance(self.customer_id), 0.0, places=2)
        self._assert_trial_balance_balanced()


class TestCustomerAdvance(_UdhariBase):
    def test_advance_created_applied_once_never_double_spent(self):
        b1 = self._make_credit_bill("AB-001", "2026-04-02", 600.0)

        # Receipt ₹1000 against ₹600 due -> ₹600 allocated + ₹400 advance
        rc_id = CustomerReceiptDAO.insert_receipt({
            "receipt_date": "2026-04-05",
            "receipt_time": "10:00",
            "customer_id": self.customer_id,
            "receipt_mode": "Cash",
            "amount": 1000.0,
            "reference_no": "ADV-1",
            "remarks": "Excess creates advance",
        })

        rc = CustomerReceiptDAO.get_by_id(rc_id)
        self.assertAlmostEqual(rc["advance_amount"], 400.0, places=2)
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_available_advance(self.customer_id), 400.0, places=2)
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_balance(self.customer_id), -400.0, places=2)

        # Next ₹400 credit bill MUST appear with ₹400 due (not hidden by legacy pool!)
        b2 = self._make_credit_bill("AB-002", "2026-04-10", 400.0)
        outstanding_before = CustomerReceiptDAO.get_outstanding_bills(self.customer_id)
        self.assertEqual(len(outstanding_before), 1)
        self.assertEqual(outstanding_before[0]["id"], b2)
        self.assertAlmostEqual(outstanding_before[0]["outstanding_balance"], 400.0, places=2)
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_balance(self.customer_id), 0.0, places=2)

        # Cannot delete receipt? Allowed BEFORE advance is applied; test over-apply first
        with self.assertRaises(ValueError):
            CustomerReceiptDAO.apply_customer_advance(
                customer_id=self.customer_id,
                sales_invoice_id=b2,
                amount=450.0,
            )

        # Apply ₹400 advance to bill 2 -> advance becomes ₹0, bill 2 due becomes ₹0
        app_ids = CustomerReceiptDAO.apply_customer_advance(
            customer_id=self.customer_id,
            sales_invoice_id=b2,
            amount=400.0,
            applied_date="2026-04-11",
            remarks="Apply advance to AB-002",
        )
        self.assertEqual(len(app_ids), 1)
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_available_advance(self.customer_id), 0.0, places=2)
        self.assertEqual(CustomerReceiptDAO.get_outstanding_bills(self.customer_id), [])

        # Ledger balance MUST STILL be 0.0 (no double-posting!)
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_balance(self.customer_id), 0.0, places=2)
        self._assert_trial_balance_balanced()

        # Attempting to re-apply / double-spend same ₹400 on a 3rd bill raises ValueError
        b3 = self._make_credit_bill("AB-003", "2026-04-12", 400.0)
        with self.assertRaises(ValueError):
            CustomerReceiptDAO.apply_customer_advance(
                customer_id=self.customer_id,
                sales_invoice_id=b3,
                amount=400.0,
            )
        # Re-applying against b2 also fails
        with self.assertRaises(ValueError):
            CustomerReceiptDAO.apply_customer_advance(
                customer_id=self.customer_id,
                sales_invoice_id=b2,
                amount=100.0,
            )

        # Cannot shrink advance below already applied via update_receipt
        with self.assertRaises(ValueError):
            CustomerReceiptDAO.update_receipt(
                rc_id,
                {
                    "receipt_date": "2026-04-05",
                    "receipt_time": "10:00",
                    "customer_id": self.customer_id,
                    "receipt_mode": "Cash",
                    "amount": 600.0,
                    "reference_no": "ADV-1",
                    "remarks": "Try shrink",
                },
                allocations=[{"sales_invoice_id": b1, "allocated_amount": 600.0}],
            )

        # Cannot delete receipt while its advance is applied
        with self.assertRaises(ValueError):
            CustomerReceiptDAO.delete_receipt(rc_id)

        # Reversing advance restores both bill 2 due and ₹400 advance
        CustomerReceiptDAO.reverse_advance_application(app_ids[0])
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_available_advance(self.customer_id), 400.0, places=2)
        out_after_rev = {b["id"]: b["outstanding_balance"] for b in CustomerReceiptDAO.get_outstanding_bills(self.customer_id)}
        self.assertAlmostEqual(out_after_rev[b2], 400.0, places=2)
        self.assertAlmostEqual(out_after_rev[b3], 400.0, places=2)
        self._assert_trial_balance_balanced()

    def test_explicit_empty_allocations_holds_full_advance(self):
        self._make_credit_bill("EA-001", "2026-04-02", 500.0)
        rc_id = CustomerReceiptDAO.insert_receipt(
            {
                "receipt_date": "2026-04-05",
                "receipt_time": "10:00",
                "customer_id": self.customer_id,
                "receipt_mode": "UPI",
                "amount": 350.0,
                "reference_no": "HOLD-ADV",
                "remarks": "Keep unallocated as advance",
            },
            allocations=[],
        )
        rc = CustomerReceiptDAO.get_by_id(rc_id)
        self.assertAlmostEqual(rc["advance_amount"], 350.0, places=2)
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_available_advance(self.customer_id), 350.0, places=2)
        out = CustomerReceiptDAO.get_outstanding_bills(self.customer_id)
        self.assertAlmostEqual(out[0]["outstanding_balance"], 500.0, places=2)
        self._assert_trial_balance_balanced()

    def test_multiple_advance_receipts_consumed_fifo(self):
        rc1 = CustomerReceiptDAO.insert_receipt(
            {
                "receipt_date": "2026-04-01",
                "receipt_time": "10:00",
                "customer_id": self.customer_id,
                "receipt_mode": "Cash",
                "amount": 200.0,
                "reference_no": "A1",
                "remarks": "",
            },
            allocations=[],
        )
        rc2 = CustomerReceiptDAO.insert_receipt(
            {
                "receipt_date": "2026-04-02",
                "receipt_time": "10:00",
                "customer_id": self.customer_id,
                "receipt_mode": "Bank",
                "amount": 300.0,
                "reference_no": "A2",
                "remarks": "",
            },
            allocations=[],
        )
        b1 = self._make_credit_bill("MF-001", "2026-04-05", 350.0)
        CustomerReceiptDAO.apply_customer_advance(self.customer_id, b1, 350.0)
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_available_advance(self.customer_id), 150.0, places=2)
        self.assertAlmostEqual(CustomerReceiptDAO.get_receipt_advance_summary(rc1)["advance_remaining"], 0.0, places=2)
        self.assertAlmostEqual(CustomerReceiptDAO.get_receipt_advance_summary(rc2)["advance_remaining"], 150.0, places=2)
        self._assert_trial_balance_balanced()


class TestReceiptPrintAndUI(_UdhariBase):
    def test_receipt_pdf_contains_allocations_and_advance_lines(self):
        b1 = self._make_credit_bill("PR-001", "2026-04-02", 600.0)
        rc1 = CustomerReceiptDAO.insert_receipt({
            "receipt_date": "2026-04-05",
            "receipt_time": "10:00",
            "customer_id": self.customer_id,
            "receipt_mode": "Cash",
            "amount": 1000.0,
            "reference_no": "PR-REF",
            "remarks": "Print test",
        })
        b2 = self._make_credit_bill("PR-002", "2026-04-07", 250.0)
        CustomerReceiptDAO.apply_customer_advance(
            self.customer_id, b2, 250.0, applied_date="2026-04-08"
        )

        # Read-only check
        conn = get_connection()
        tables = ("customer_receipts", "customer_receipt_allocations", "customer_advance_applications", "ledger_transactions")
        before = tuple(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables)
        conn.close()

        pdf_path = Path(self.tmp.name) / "udhari_receipt.pdf"
        generate_customer_receipt(rc1, pdf_path)
        data = pdf_path.read_bytes()

        conn = get_connection()
        after = tuple(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables)
        conn.close()
        self.assertEqual(before, after)

        for token in (
            b"PR-001",
            b"2026-04-02",
            b"600.00",
            b"0.00",
            b"Advance Created: 400.00",
            b"Advance Applied: 250.00",
            b"PR-002",
            b"Advance Remaining: 150.00",
        ):
            self.assertIn(token, data, f"Missing {token!r} in receipt PDF")

        rec, items = _receipt_data(rc1)
        preview = preview_document("Customer Receipt", rec, items)
        self.assertIn("Bill No | Date | Bill Due | Allocated Now | Balance Left", preview)
        self.assertIn("PR-001 | 2026-04-02 | 600.00 | 600.00 | 0.00", preview)

    def test_historical_receipt_print_keeps_original_bill_due(self):
        b1 = self._make_credit_bill("HP-001", "2026-04-01", 500.0)
        rc1 = CustomerReceiptDAO.insert_receipt({
            "receipt_date": "2026-04-02",
            "receipt_time": "10:00",
            "customer_id": self.customer_id,
            "receipt_mode": "Cash",
            "amount": 300.0,
            "reference_no": "R1",
            "remarks": "",
        })
        rc2 = CustomerReceiptDAO.insert_receipt({
            "receipt_date": "2026-04-05",
            "receipt_time": "10:00",
            "customer_id": self.customer_id,
            "receipt_mode": "Cash",
            "amount": 200.0,
            "reference_no": "R2",
            "remarks": "",
        })

        a1 = CustomerReceiptDAO.get_receipt_allocations(rc1)[0]
        a2 = CustomerReceiptDAO.get_receipt_allocations(rc2)[0]
        self.assertAlmostEqual(a1["bill_due"], 500.0, places=2)
        self.assertAlmostEqual(a1["allocated_amount"], 300.0, places=2)
        self.assertAlmostEqual(a1["balance_left"], 200.0, places=2)
        self.assertAlmostEqual(a2["bill_due"], 200.0, places=2)
        self.assertAlmostEqual(a2["allocated_amount"], 200.0, places=2)
        self.assertAlmostEqual(a2["balance_left"], 0.0, places=2)

    def test_ui_fifo_manual_and_advance_display(self):
        self._make_credit_bill("UI-001", "2026-04-02", 500.0)
        self._make_credit_bill("UI-002", "2026-04-05", 400.0)

        dlg = _CustomerReceiptEntryDialog()
        self.assertEqual(dlg.alloc_mode_combo.currentText(), dlg.MODE_FIFO)
        dlg.customer_selector.set_selected_id(self.customer_id)
        dlg.amount_edit.setText("650.00")
        dlg._on_amount_edited("650.00")
        self.assertEqual(dlg._bill_table.item(0, 4).text(), "500.00")
        self.assertEqual(dlg._bill_table.item(1, 4).text(), "150.00")

        # Excess receipt shows Advance Created instead of blocking
        dlg.amount_edit.setText("1100.00")
        dlg._on_amount_edited("1100.00")
        self.assertIn("200.00", dlg._tot_adv_lbl.text())

        # Switch to Manual mode: editing a cell does NOT overwrite receipt amount
        dlg.alloc_mode_combo.setCurrentText(dlg.MODE_MANUAL)
        dlg._bill_table.item(0, 4).setText("200.00")
        dlg._bill_table.item(1, 4).setText("300.00")
        self.assertEqual(dlg.amount_edit.text(), "1100.00")
        self.assertIn("500.00", dlg._tot_paid_lbl.text())
        self.assertIn("600.00", dlg._tot_adv_lbl.text())

        # Seed a real advance and verify UI badge + Apply Advance button enabled
        CustomerReceiptDAO.insert_receipt({
            "receipt_date": "2026-04-06",
            "receipt_time": "10:00",
            "customer_id": self.customer_id,
            "receipt_mode": "Cash",
            "amount": 1000.0,
            "reference_no": "UI-ADV",
            "remarks": "",
        })
        self._make_credit_bill("UI-003", "2026-04-08", 200.0)
        dlg._on_customer_changed(-1)
        self.assertIn("100.00", dlg.advance_available_label.text())
        self.assertTrue(dlg._apply_adv_btn.isEnabled())

        page = CustomerReceiptPage()
        self.assertEqual(page._hist_table.columnCount(), 9)
        self.assertEqual(page._hist_table.horizontalHeaderItem(8).text(), "Advance (₹)")
        self._assert_trial_balance_balanced()

    def test_legacy_db_schema_upgrade_idempotent(self):
        legacy_fd, legacy_path = tempfile.mkstemp(prefix="pharmacy_legacy_adv_", suffix=".db")
        os.close(legacy_fd)
        orig = os.environ.get("PHARMACY_DB")
        try:
            conn = sqlite3.connect(legacy_path)
            conn.execute(
                """CREATE TABLE customer_receipts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    voucher_no TEXT NOT NULL UNIQUE,
                    receipt_date TEXT NOT NULL,
                    receipt_time TEXT DEFAULT '',
                    customer_id INTEGER NOT NULL,
                    receipt_mode TEXT DEFAULT 'Cash',
                    amount REAL DEFAULT 0.0,
                    reference_no TEXT DEFAULT '',
                    remarks TEXT DEFAULT ''
                )"""
            )
            conn.execute(
                "INSERT INTO customer_receipts (voucher_no, receipt_date, customer_id, amount) "
                "VALUES ('OLD-001', '2025-01-01', 1, 250.0)"
            )
            conn.commit()
            conn.close()

            os.environ["PHARMACY_DB"] = legacy_path
            init_database()
            init_database()  # idempotent second run

            conn = get_connection()
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(customer_receipts)").fetchall()}
                self.assertIn("advance_amount", cols)
                tbl = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='customer_advance_applications'"
                ).fetchone()
                self.assertIsNotNone(tbl)
                old_row = conn.execute(
                    "SELECT amount, advance_amount FROM customer_receipts WHERE voucher_no='OLD-001'"
                ).fetchone()
                self.assertEqual(old_row[0], 250.0)
                self.assertIsNone(old_row[1])  # legacy receipt stays NULL
            finally:
                conn.close()
        finally:
            if orig is None:
                os.environ.pop("PHARMACY_DB", None)
            else:
                os.environ["PHARMACY_DB"] = orig
            if os.path.exists(legacy_path):
                os.remove(legacy_path)


if __name__ == "__main__":
    unittest.main()
