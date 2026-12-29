"""Comprehensive unit and UI tests for Item 5: Multi-Payment Split (Cash + UPI + Card + Credit)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from database import auth, financial_year
from database.account_roles import (
    ROLE_BANK,
    ROLE_CASH,
    ROLE_OUTPUT_CGST,
    ROLE_OUTPUT_SGST,
    ROLE_SALES,
    ensure_system_ledgers,
)
from database.accounting_posting import (
    PostingError,
    SOURCE_COUNTER_SALE,
    posting_engine,
)
from database.connection import get_connection, init_database
from database.counter_sale_a6_bill import (
    generate_counter_sale_pdf,
    paginate_counter_sale_bill,
)
from database.customer_dao import CustomerDAO
from database.customer_receipt_dao import CustomerReceiptDAO
from database.day_end_dao import DayEndDAO
from database.document_printing import _document_lines
from database.item_dao import ItemDAO
from database.trial_balance_dao import TrialBalanceDAO
from database.payment_split import PaymentSplitError
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.sales_reports_dao import SalesReportsDAO
from database.supplier_dao import SupplierDAO
from screens.counter_sale import CounterSalePage, SalesBillReviewDialog


def _item_payload(item_id: int, batch_id: int, qty: float = 1.0, mrp: float = 100.0) -> dict:
    amt = round(qty * mrp, 2)
    return {
        "item_id": item_id,
        "stock_batch_id": batch_id,
        "pack_size": "1",
        "location": "A1",
        "batch_no": "MP-B1",
        "expiry": "12/28",
        "mrp": mrp,
        "sale_qty": qty,
        "discount_amount": 0.0,
        "amount": amt,
    }


class MultiPaymentSplitBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        fd, self._db_path = tempfile.mkstemp(prefix="pharmacy_multipay_", suffix=".db")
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
            unit_id = conn.execute(
                "INSERT INTO units (unit_name) VALUES ('10 TAB')"
            ).lastrowid
            comp_id = conn.execute(
                "INSERT INTO companies (company_name, short_name) VALUES ('Split Labs', 'SL')"
            ).lastrowid
            doc_id = conn.execute(
                "INSERT INTO doctors (doctor_name) VALUES ('DR. SPLIT TEST')"
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

        self.supplier_id = SupplierDAO.insert("Split Supplier")
        self.doctor_id = doc_id
        self.walkin_id = CustomerDAO.get_or_create_walkin()
        self.customer_id = CustomerDAO.insert("RAJESH KAPOOR", contact_no="9890123456", address="MG Road")
        self.customer_ledger_id = CustomerDAO.get_by_id(self.customer_id)["ledger_id"]

        self.item_id = ItemDAO.insert(
            item_name="MULTIPAY TAB",
            unit_id=unit_id,
            company_id=comp_id,
            pack_size="1",
            tax_structure="GST 0%",
            mrp=100.0,
            rate=60.0,
        )
        PurchaseDAO.insert_invoice(
            voucher_no="PV-MP-01",
            voucher_date="2026-06-10",
            voucher_time="10:00",
            purchase_type="Cash",
            supplier_id=self.supplier_id,
            invoice_no="SUP-MP-01",
            invoice_date="2026-06-10",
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
            remarks="",
            items=[{
                "item_id": self.item_id,
                "pack_size": "1",
                "pay_qty": 100.0,
                "free_qty": 0.0,
                "batch_no": "MP-B1",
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
        conn = get_connection()
        try:
            self.batch_id = conn.execute(
                "SELECT id FROM stock_batches WHERE item_id = ? AND batch_no = 'MP-B1'",
                (self.item_id,),
            ).fetchone()["id"]
        finally:
            conn.close()

    def tearDown(self):
        if self._orig_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self._orig_db
        if os.path.exists(self._db_path):
            try:
                os.remove(self._db_path)
            except OSError:
                pass

    def _role_ledger_id(self, role: str) -> int:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT id FROM account_ledgers WHERE system_role = ?",
                (role,),
            ).fetchone()
            self.assertIsNotNone(row, f"Missing ledger for role {role}")
            return int(row["id"])
        finally:
            conn.close()

    def _sale_ledger_nets(self, sale_id: int) -> dict[int, float]:
        rows = posting_engine.get_posting_rows(SOURCE_COUNTER_SALE, sale_id)
        nets: dict[int, float] = {}
        for r in rows:
            lid = int(r["ledger_id"])
            nets[lid] = round(nets.get(lid, 0.0) + float(r["debit"] or 0.0) - float(r["credit"] or 0.0), 2)
        return nets


class TestMultiPaymentSplitDAOAndAccounting(MultiPaymentSplitBase):
    def test_01_mixed_split_cash_upi_card_credit_persists_and_posts_balanced(self):
        """Mixed Cash + UPI + Card + Credit == net_amount stores splits and balances Dr==Cr."""
        # Total = 1000: Cash 200 + UPI 300 + Card 150 + Credit 350 = 1000
        sale_id = SalesDAO.insert_invoice(
            bill_no="MP-001",
            sale_date="2026-06-15",
            sale_time="11:30",
            sale_type="Split",
            customer_id=self.customer_id,
            patient_name="RAJESH KAPOOR",
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=650.0,
            total_amount=1000.0,
            round_off=0.0,
            net_amount=1000.0,
            remarks="Mixed 4-way split",
            items=[_item_payload(self.item_id, self.batch_id, qty=10.0, mrp=100.0)],
            cash_amount=200.0,
            upi_amount=300.0,
            card_amount=150.0,
            credit_amount=350.0,
        )
        inv = SalesDAO.get_by_id(sale_id)
        self.assertEqual(inv["sale_type"], "Split")
        self.assertAlmostEqual(inv["cash_amount"], 200.0)
        self.assertAlmostEqual(inv["upi_amount"], 300.0)
        self.assertAlmostEqual(inv["card_amount"], 150.0)
        self.assertAlmostEqual(inv["credit_amount"], 350.0)
        self.assertAlmostEqual(inv["paid_amount"], 650.0)

        # Accounting legs: CASH=200, BANK=(300+150)=450, Customer AR=350, SALES=-1000
        nets = self._sale_ledger_nets(sale_id)
        self.assertAlmostEqual(nets[self._role_ledger_id(ROLE_CASH)], 200.0)
        self.assertAlmostEqual(nets[self._role_ledger_id(ROLE_BANK)], 450.0)
        self.assertAlmostEqual(nets[self.customer_ledger_id], 350.0)
        self.assertAlmostEqual(nets[self._role_ledger_id(ROLE_SALES)], -1000.0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # Customer Ledger / Outstanding reflects ONLY Credit portion (350), not Cash/UPI/Card!
        bal = CustomerReceiptDAO.get_customer_balance(self.customer_id)
        self.assertAlmostEqual(bal, 350.0)
        outstanding = CustomerReceiptDAO.get_outstanding_bills(self.customer_id)
        self.assertEqual(len(outstanding), 1)
        self.assertAlmostEqual(outstanding[0]["outstanding_balance"], 350.0)

    def test_02_split_mismatch_is_blocked_without_db_or_ledger_mutation(self):
        """Split total != net_amount (outside +/-0.01) raises PaymentSplitError cleanly."""
        with self.assertRaises(PaymentSplitError):
            SalesDAO.insert_invoice(
                bill_no="MP-BAD",
                sale_date="2026-06-15",
                sale_time="11:35",
                sale_type="Split",
                customer_id=self.customer_id,
                patient_name="RAJESH KAPOOR",
                doctor_id=None,
                discount=0.0,
                paid_amount=400.0,
                total_amount=500.0,
                round_off=0.0,
                net_amount=500.0,
                remarks="",
                items=[_item_payload(self.item_id, self.batch_id, qty=5.0, mrp=100.0)],
                cash_amount=200.0,
                upi_amount=150.0,
                card_amount=50.0,
                credit_amount=50.0,  # sums to 450 != 500
            )
        self.assertEqual(len(SalesDAO.get_all()), 0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    def test_03_credit_gt_zero_without_named_customer_blocked(self):
        """Credit > 0 on WALKIN (None or WALKIN id) must be rejected."""
        for cid, pname in ((None, "WALKIN"), (self.walkin_id, "WALKIN"), (self.walkin_id, "")):
            with self.subTest(customer_id=cid, patient=pname):
                with self.assertRaises(PaymentSplitError):
                    SalesDAO.insert_invoice(
                        bill_no=None,
                        sale_date="2026-06-15",
                        sale_time="11:40",
                        sale_type="Split",
                        customer_id=cid,
                        patient_name=pname,
                        doctor_id=None,
                        discount=0.0,
                        paid_amount=100.0,
                        total_amount=200.0,
                        round_off=0.0,
                        net_amount=200.0,
                        remarks="",
                        items=[_item_payload(self.item_id, self.batch_id, qty=2.0, mrp=100.0)],
                        cash_amount=100.0,
                        upi_amount=0.0,
                        card_amount=0.0,
                        credit_amount=100.0,
                    )
        self.assertEqual(len(SalesDAO.get_all()), 0)

        # However, Walk-in Cash + UPI + Card with credit=0 succeeds!
        ok_id = SalesDAO.insert_invoice(
            bill_no="",
            sale_date="2026-06-15",
            sale_time="11:42",
            sale_type="Split",
            customer_id=self.walkin_id,
            patient_name="WALKIN",
            doctor_id=None,
            discount=0.0,
            paid_amount=300.0,
            total_amount=300.0,
            round_off=0.0,
            net_amount=300.0,
            remarks="",
            items=[_item_payload(self.item_id, self.batch_id, qty=3.0, mrp=100.0)],
            cash_amount=100.0,
            upi_amount=150.0,
            card_amount=50.0,
            credit_amount=0.0,
        )
        nets = self._sale_ledger_nets(ok_id)
        self.assertAlmostEqual(nets[self._role_ledger_id(ROLE_CASH)], 100.0)
        self.assertAlmostEqual(nets[self._role_ledger_id(ROLE_BANK)], 200.0)
        self.assertNotIn(self.customer_ledger_id, nets)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    def test_04_day_end_and_daily_profit_count_cash_only_and_preserve_legacy_null(self):
        """Day-end cash totals count ONLY Cash part; legacy NULL rows follow legacy rule."""
        day = "2026-06-16"
        # 1. Mixed split bill: Total 1000 (Cash 150, UPI 350, Card 200, Credit 300)
        SalesDAO.insert_invoice(
            bill_no="MP-DAY-1",
            sale_date=day,
            sale_time="10:00",
            sale_type="Split",
            customer_id=self.customer_id,
            patient_name="RAJESH KAPOOR",
            doctor_id=None,
            discount=0.0,
            paid_amount=700.0,
            total_amount=1000.0,
            round_off=0.0,
            net_amount=1000.0,
            remarks="",
            items=[_item_payload(self.item_id, self.batch_id, qty=10.0, mrp=100.0)],
            cash_amount=150.0,
            upi_amount=350.0,
            card_amount=200.0,
            credit_amount=300.0,
        )
        # 2. Pure UPI bill: Total 250 (Cash 0, UPI 250)
        SalesDAO.insert_invoice(
            bill_no="",
            sale_date=day,
            sale_time="10:15",
            sale_type="UPI",
            customer_id=self.walkin_id,
            patient_name="WALKIN",
            doctor_id=None,
            discount=0.0,
            paid_amount=250.0,
            total_amount=250.0,
            round_off=0.0,
            net_amount=250.0,
            remarks="",
            items=[_item_payload(self.item_id, self.batch_id, qty=2.5, mrp=100.0)],
            cash_amount=0.0,
            upi_amount=250.0,
            card_amount=0.0,
            credit_amount=0.0,
        )
        # 3. Legacy pre-upgrade row with NULL split columns: Cash 400 + Credit Card 100
        conn = get_connection()
        try:
            conn.execute(
                """
                INSERT INTO sales_invoices (
                    bill_no, sale_date, sale_time, sale_type, customer_id, patient_name,
                    paid_amount, total_amount, net_amount,
                    cash_amount, upi_amount, card_amount, credit_amount
                ) VALUES ('LEG-CASH', ?, '10:30', 'Cash', ?, 'WALKIN', 400.0, 400.0, 400.0, NULL, NULL, NULL, NULL)
                """,
                (day, self.walkin_id),
            )
            conn.execute(
                """
                INSERT INTO sales_invoices (
                    bill_no, sale_date, sale_time, sale_type, customer_id, patient_name,
                    paid_amount, total_amount, net_amount,
                    cash_amount, upi_amount, card_amount, credit_amount
                ) VALUES ('LEG-CARD', ?, '10:45', 'Credit Card', ?, 'RAJESH KAPOOR', 100.0, 100.0, 100.0, NULL, NULL, NULL, NULL)
                """,
                (day, self.customer_id),
            )
            conn.commit()
        finally:
            conn.close()

        # Expected sums for 2026-06-16:
        # Cash = 150 + 0 + 400 (legacy Cash) = 550
        # UPI = 350 + 250 = 600
        # Card = 200 + 100 (legacy Credit Card) = 300
        # Credit = 300
        # Net Sales = 1000 + 250 + 400 + 100 = 1750
        profit_res = SalesReportsDAO.get_daily_profit_calculation(day, day)
        self.assertEqual(len(profit_res["rows"]), 1)
        row = profit_res["rows"][0]
        self.assertAlmostEqual(row["cash_sales"], 550.0)
        self.assertAlmostEqual(row["upi_sales"], 600.0)
        self.assertAlmostEqual(row["card_sales"], 300.0)
        self.assertAlmostEqual(row["credit_sales"], 300.0)
        self.assertAlmostEqual(row["net_sales"], 1750.0)
        self.assertAlmostEqual(row["net_cash_received"], 550.0)

        day_sales = DayEndDAO.get_sales_summary(day)
        self.assertAlmostEqual(day_sales["counter_sales"], 550.0)
        self.assertAlmostEqual(day_sales["cash_sales"], 550.0)
        self.assertAlmostEqual(day_sales["upi_sales"], 600.0)
        self.assertAlmostEqual(day_sales["card_sales"], 300.0)
        self.assertAlmostEqual(day_sales["credit_sales"], 300.0)
        self.assertAlmostEqual(day_sales["net"], 1750.0)

    def test_05_edit_and_delete_split_bill_updates_and_reverses_all_ledgers(self):
        """Editing and deleting a split invoice adjusts Cash, Bank, Customer AR, and stock cleanly."""
        sale_id = SalesDAO.insert_invoice(
            bill_no="MP-ED-1",
            sale_date="2026-06-17",
            sale_time="12:00",
            sale_type="Split",
            customer_id=self.customer_id,
            patient_name="RAJESH KAPOOR",
            doctor_id=None,
            discount=0.0,
            paid_amount=600.0,
            total_amount=800.0,
            round_off=0.0,
            net_amount=800.0,
            remarks="Initial",
            items=[_item_payload(self.item_id, self.batch_id, qty=8.0, mrp=100.0)],
            cash_amount=200.0,
            upi_amount=300.0,
            card_amount=100.0,
            credit_amount=200.0,
        )
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_balance(self.customer_id), 200.0)

        # Edit split: Cash 100, UPI 50, Card 150, Credit 200 on reduced net 500
        SalesDAO.update_invoice(
            invoice_id=sale_id,
            bill_no="MP-ED-1",
            sale_date="2026-06-17",
            sale_time="12:10",
            sale_type="Split",
            customer_id=self.customer_id,
            patient_name="RAJESH KAPOOR",
            doctor_id=None,
            discount=0.0,
            paid_amount=300.0,
            total_amount=500.0,
            round_off=0.0,
            net_amount=500.0,
            remarks="Edited",
            items=[_item_payload(self.item_id, self.batch_id, qty=5.0, mrp=100.0)],
            cash_amount=100.0,
            upi_amount=50.0,
            card_amount=150.0,
            credit_amount=200.0,
        )
        inv = SalesDAO.get_by_id(sale_id)
        self.assertAlmostEqual(inv["cash_amount"], 100.0)
        self.assertAlmostEqual(inv["upi_amount"], 50.0)
        self.assertAlmostEqual(inv["card_amount"], 150.0)
        self.assertAlmostEqual(inv["credit_amount"], 200.0)

        nets = self._sale_ledger_nets(sale_id)
        self.assertAlmostEqual(nets[self._role_ledger_id(ROLE_CASH)], 100.0)
        self.assertAlmostEqual(nets[self._role_ledger_id(ROLE_BANK)], 200.0)
        self.assertAlmostEqual(nets[self.customer_ledger_id], 200.0)
        self.assertAlmostEqual(nets[self._role_ledger_id(ROLE_SALES)], -500.0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # Delete the split bill -> all legs reverse to 0, stock returns to 100
        SalesDAO.delete_invoice(sale_id)
        self.assertIsNone(SalesDAO.get_by_id(sale_id))
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_balance(self.customer_id), 0.0)
        active_nets = {k: v for k, v in self._sale_ledger_nets(sale_id).items() if abs(v) > 0.005}
        self.assertEqual(active_nets, {})
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    def test_06_a6_print_and_document_lines_handle_split_bill(self):
        """A6 cash memo pagination/PDF and document lines render split bills cleanly."""
        sale_id = SalesDAO.insert_invoice(
            bill_no="MP-PRT-1",
            sale_date="2026-06-18",
            sale_time="14:00",
            sale_type="Split",
            customer_id=self.customer_id,
            patient_name="RAJESH KAPOOR",
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=300.0,
            total_amount=400.0,
            round_off=0.0,
            net_amount=400.0,
            remarks="",
            items=[_item_payload(self.item_id, self.batch_id, qty=4.0, mrp=100.0)],
            cash_amount=100.0,
            upi_amount=150.0,
            card_amount=50.0,
            credit_amount=100.0,
        )
        inv = SalesDAO.get_by_id(sale_id)
        items = SalesDAO.get_invoice_items(sale_id)
        lines = _document_lines("Sales Bill", inv, items)
        self.assertTrue(any("Payment Split:" in ln and "Cash: 100.00" in ln and "UPI: 150.00" in ln for ln in lines))

        pages = paginate_counter_sale_bill(sale_id)
        self.assertEqual(len(pages), 1)
        out_pdf = os.path.join(tempfile.gettempdir(), "mp_split_a6_test.pdf")
        if os.path.exists(out_pdf):
            os.remove(out_pdf)
        try:
            res_path = generate_counter_sale_pdf(sale_id, out_pdf)
            self.assertTrue(os.path.exists(res_path))
            self.assertGreater(os.path.getsize(res_path), 1000)
        finally:
            if os.path.exists(out_pdf):
                os.remove(out_pdf)


class TestMultiPaymentSplitUI(MultiPaymentSplitBase):
    def setUp(self):
        super().setUp()
        self._msg_warnings: list[tuple] = []
        self._msg_criticals: list[tuple] = []

        def _cap_warn(*args, **kwargs):
            self._msg_warnings.append(args)
            return QMessageBox.Ok

        def _cap_crit(*args, **kwargs):
            self._msg_criticals.append(args)
            return QMessageBox.Ok

        p = patch.multiple(
            QMessageBox,
            warning=_cap_warn,
            critical=_cap_crit,
            information=lambda *a, **kw: QMessageBox.Ok,
            question=lambda *a, **kw: QMessageBox.Yes,
        )
        p.start()
        self.addCleanup(p.stop)

    def test_07_counter_sale_review_dialog_split_workflow_and_validations(self):
        """UI flow in CounterSalePage + SalesBillReviewDialog validates and saves 4-way split."""
        page = CounterSalePage()
        page.show()
        self._app.processEvents()
        self.addCleanup(lambda: (page.hide(), page.deleteLater(), self._app.processEvents()))

        panel = page._sale_panel
        # Entry bar stays full width across panel (sanity check)
        self.assertEqual(panel._entry_bar.width(), panel.width())

        idx_c = panel.customer_combo.findData(self.customer_id)
        self.assertGreaterEqual(idx_c, 0)
        panel.customer_combo.setCurrentIndex(idx_c)
        panel.patient_name_edit.setText("RAJESH KAPOOR")

        idx_i = panel._entry_bar.item_combo.findData(self.item_id)
        panel._entry_bar.item_combo.setCurrentIndex(idx_i)
        self._app.processEvents()
        b_idx = panel._entry_bar.batch_combo.findData(self.batch_id)
        panel._entry_bar.batch_combo.setCurrentIndex(b_idx if b_idx >= 0 else 0)
        self._app.processEvents()
        panel._entry_bar.qty_edit.setText("5")  # 5 * 100 = 500
        panel._entry_bar.add_btn.click()
        self._app.processEvents()
        self.assertEqual(len(panel._item_rows), 1)

        dlg = SalesBillReviewDialog(panel, page)
        dlg.show()
        self._app.processEvents()
        self.addCleanup(lambda: (dlg.hide(), dlg.deleteLater(), self._app.processEvents()))
        rp = dlg._panel

        # Default Cash mode auto-allocates Cash = 500.00
        self.assertEqual(rp.cash_edit.text(), "500.00")
        self.assertEqual(rp.upi_edit.text(), "0.00")
        self.assertEqual(rp.card_edit.text(), "0.00")
        self.assertEqual(rp.credit_edit.text(), "0.00")

        # Entry bar inside dialog also keeps full width relative to panel
        self.assertEqual(rp._entry_bar.width(), rp.width())

        # Invalid mismatch should warn and fail validation
        self._msg_warnings.clear()
        rp.cash_edit.setText("100.00")
        rp.upi_edit.setText("100.00")
        rp.card_edit.setText("0.00")
        rp.credit_edit.setText("0.00")
        self.assertFalse(rp._validate_for_commit())
        self.assertTrue(len(self._msg_warnings) > 0)

        # Credit > 0 on WALKIN blocked cleanly
        self._msg_warnings.clear()
        w_idx = rp.customer_combo.findData(self.walkin_id)
        rp.customer_combo.setCurrentIndex(w_idx)
        rp.credit_edit.setText("300.00")
        self.assertFalse(rp._validate_for_commit())
        self.assertTrue(any("Customer" in str(a[2]) for a in self._msg_warnings))

        # Switch back to named customer, allocate Cash 100 + UPI 150 + Card 100 + Credit 150 = 500
        rp.customer_combo.setCurrentIndex(rp.customer_combo.findData(self.customer_id))
        rp.cash_edit.setText("100.00")
        rp.upi_edit.setText("150.00")
        rp.card_edit.setText("100.00")
        rp._balance_remaining_to_credit()
        self.assertEqual(rp.credit_edit.text(), "150.00")
        self.assertEqual(rp.paid_edit.text(), "350.00")
        self.assertEqual(rp.sale_type_combo.currentText(), "Split")

        self._msg_warnings.clear()
        self._msg_criticals.clear()
        dlg._on_final_save()
        self._app.processEvents()
        self.assertEqual(self._msg_warnings, [])
        self.assertEqual(self._msg_criticals, [])
        self.assertTrue(rp.was_saved)

        saved = SalesDAO.get_all()[-1]
        self.assertEqual(saved["sale_type"], "Split")
        self.assertAlmostEqual(saved["cash_amount"], 100.0)
        self.assertAlmostEqual(saved["upi_amount"], 150.0)
        self.assertAlmostEqual(saved["card_amount"], 100.0)
        self.assertAlmostEqual(saved["credit_amount"], 150.0)
        self.assertAlmostEqual(CustomerReceiptDAO.get_customer_balance(self.customer_id), 150.0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    def test_08_default_single_payment_modes_and_tolerance_rounding(self):
        """Quick Cash walkin and Credit customer sales default smoothly; 0.01 diff keeps TB balanced."""
        # Quick Cash sale without split args (backward-compatible signature)
        walkin_cash_id = SalesDAO.insert_invoice(
            bill_no="",
            sale_date="2026-06-19",
            sale_time="09:00",
            sale_type="Cash",
            customer_id=self.walkin_id,
            patient_name="WALKIN",
            doctor_id=None,
            discount=0.0,
            paid_amount=200.0,
            total_amount=200.0,
            round_off=0.0,
            net_amount=200.0,
            remarks="",
            items=[_item_payload(self.item_id, self.batch_id, qty=2.0, mrp=100.0)],
        )
        inv_c = SalesDAO.get_by_id(walkin_cash_id)
        self.assertEqual(inv_c["sale_type"], "Cash")
        self.assertAlmostEqual(inv_c["cash_amount"], 200.0)
        self.assertAlmostEqual(inv_c["credit_amount"], 0.0)

        # Quick Credit sale without split args -> credit_amount = net_amount
        cust_cr_id = SalesDAO.insert_invoice(
            bill_no="MP-DEF-CR",
            sale_date="2026-06-19",
            sale_time="09:15",
            sale_type="Credit",
            customer_id=self.customer_id,
            patient_name="RAJESH KAPOOR",
            doctor_id=None,
            discount=0.0,
            paid_amount=0.0,
            total_amount=300.0,
            round_off=0.0,
            net_amount=300.0,
            remarks="",
            items=[_item_payload(self.item_id, self.batch_id, qty=3.0, mrp=100.0)],
        )
        inv_cr = SalesDAO.get_by_id(cust_cr_id)
        self.assertEqual(inv_cr["sale_type"], "Credit")
        self.assertAlmostEqual(inv_cr["cash_amount"], 0.0)
        self.assertAlmostEqual(inv_cr["credit_amount"], 300.0)

        # Split within 0.01 tolerance (99.99 vs 100.00) must still keep Trial Balance strictly balanced
        tol_id = SalesDAO.insert_invoice(
            bill_no="MP-TOL-1",
            sale_date="2026-06-19",
            sale_time="09:30",
            sale_type="Split",
            customer_id=self.customer_id,
            patient_name="RAJESH KAPOOR",
            doctor_id=None,
            discount=0.0,
            paid_amount=99.99,
            total_amount=100.0,
            round_off=0.0,
            net_amount=100.0,
            remarks="",
            items=[_item_payload(self.item_id, self.batch_id, qty=1.0, mrp=100.0)],
            cash_amount=40.00,
            upi_amount=59.99,
            card_amount=0.0,
            credit_amount=0.0,
        )
        self.assertGreater(tol_id, 0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    def test_09_single_mode_reopen_roundoff_and_walkin_paid_edit_compat(self):
        """Reopening single-mode rounded bill, main-panel save with paid_edit, and WALKIN Cash save all succeed."""
        # 1. Reopen a single-mode Cash bill whose DB net was unrounded (22.76) -> UI rounds to 23.00
        sale_id = SalesDAO.insert_invoice(
            bill_no="MP-ROUND-1",
            sale_date="2026-06-20",
            sale_time="10:00",
            sale_type="Cash",
            customer_id=self.customer_id,
            patient_name="RAJESH KAPOOR",
            doctor_id=None,
            discount=0.0,
            paid_amount=22.76,
            total_amount=22.76,
            round_off=0.0,
            net_amount=22.76,
            remarks="",
            items=[{
                "item_id": self.item_id,
                "stock_batch_id": self.batch_id,
                "pack_size": "1",
                "location": "A1",
                "batch_no": "MP-B1",
                "expiry": "12/28",
                "mrp": 22.76,
                "sale_qty": 1.0,
                "discount_amount": 0.0,
                "amount": 22.76,
            }],
        )
        page = CounterSalePage()
        page.show()
        self._app.processEvents()
        self.addCleanup(lambda: (page.hide(), page.deleteLater(), self._app.processEvents()))

        panel = page._sale_panel
        panel.load_invoice(SalesDAO.get_by_id(sale_id))
        self._app.processEvents()
        self.assertEqual(panel.cash_edit.text(), "23.00")
        panel.patient_name_edit.setText("RAJESH KAPOOR RENAMED")
        self._msg_warnings.clear()
        self._msg_criticals.clear()
        panel._commit_sale()
        self._app.processEvents()
        self.assertEqual(self._msg_warnings, [])
        self.assertEqual(self._msg_criticals, [])
        updated = SalesDAO.get_by_id(sale_id)
        self.assertEqual(updated["patient_name"], "RAJESH KAPOOR RENAMED")
        self.assertAlmostEqual(updated["cash_amount"], 23.0)

        # 2. Main panel _on_save() with legacy paid_edit set on WALKIN still opens SalesBillReviewDialog
        page2 = CounterSalePage()
        page2.show()
        self._app.processEvents()
        self.addCleanup(lambda: (page2.hide(), page2.deleteLater(), self._app.processEvents()))
        p2 = page2._sale_panel
        p2._entry_bar.item_combo.setCurrentIndex(p2._entry_bar.item_combo.findData(self.item_id))
        self._app.processEvents()
        p2._entry_bar.batch_combo.setCurrentIndex(p2._entry_bar.batch_combo.findData(self.batch_id))
        self._app.processEvents()
        p2._entry_bar.qty_edit.setText("1")  # 100.00
        p2._entry_bar.add_btn.click()
        self._app.processEvents()
        p2.paid_edit.setText("5.00")
        p2._recalc_totals()
        self._msg_warnings.clear()
        p2._on_save()
        self._app.processEvents()
        self.assertIsNotNone(getattr(p2, "_review_dialog", None))
        p2._review_dialog.close()

        # 3. WALKIN Cash commit with unrounded/legacy paid_edit (without touching split boxes) -> Cash=net_r, Credit=0
        before_cnt = len(SalesDAO.get_all())
        p2.patient_name_edit.setText("")
        p2.paid_edit.setText("22.76")
        p2._recalc_totals()
        p2._commit_sale()
        self._app.processEvents()
        self.assertEqual(self._msg_warnings, [])
        self.assertEqual(self._msg_criticals, [])
        self.assertEqual(len(SalesDAO.get_all()), before_cnt + 1)
        walkin_saved = max(SalesDAO.get_all(), key=lambda r: r["id"])
        self.assertEqual(walkin_saved["patient_name"], "WALKIN")
        self.assertEqual(walkin_saved["sale_type"], "Cash")
        self.assertAlmostEqual(walkin_saved["cash_amount"], 100.0)
        self.assertAlmostEqual(walkin_saved["credit_amount"], 0.0)
        self.assertTrue(TrialBalanceDAO.verify_balanced())


if __name__ == "__main__":
    unittest.main(verbosity=2)
