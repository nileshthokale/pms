"""Tests for Item 10 — Header Discount Distribution (Purchase + Sale).

Covers:
1. Proportional rounding math (`distribute_header_discount` / `distribute_header_discount_decimal`):
   - Exact split: [100, 300] with header discount 40 -> [10.00, 30.00]
   - Odd 1-paisa reconciliation: [33.33, 66.67] & [100, 100, 100] with odd discount -> exact sum == header discount
   - Zero / negative / zero-weight / capped cases
2. Purchase header `bill_discount > 0` across 2+ items (5% & 12% GST, intra-state and inter-state):
   - Line `header_discount_share`, `taxable_amount`, `cgst_amount`, `sgst_amount`, `igst_amount`,
     `gst_amount`, `purchase_rate`, `net_rate`, `pp` reflect proportional discount
   - `sum(line header_discount_share) == bill_discount` exact to the paisa
   - Header GST totals == sum of line GST totals
   - Update invoice and stock batch `net_rate` reflect discounted `net_rate`
   - Exact before-vs-after numeric proof
3. Sale header `discount > 0` across 2+ items (5% & 12% GST, MRP-inclusive, intra-state and inter-state):
   - Line `header_discount_share` sums to `discount` exact to the paisa
   - Line taxable, CGST/SGST/IGST extracted from `line_amount - line_hdr_disc_share`
   - `sum(line taxable + cgst + sgst + igst) == discounted net`
   - Line discount + header discount combined cleanly without double-counting
   - `CounterSalePage` / `_SalePanel` UI banner & save match DAO totals
4. `GSTReportDAO` and `PostingEngine` / `TrialBalanceDAO`:
   - `GSTReportDAO` line sums reconcile with invoice header taxable & GST totals
   - Trial Balance balanced (`Dr == Cr`) for both discounted purchase and discounted sale
5. Zero header discount regression (`bill_discount=0`, `discount=0`):
   - Byte-identical numbers to pre-change behavior.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from decimal import Decimal

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication, QMessageBox

app = QApplication.instance() or QApplication(sys.argv)

from database import auth, financial_year
from database.account_roles import (
    ROLE_CASH,
    ROLE_INPUT_CGST,
    ROLE_INPUT_SGST,
    ROLE_OUTPUT_CGST,
    ROLE_OUTPUT_SGST,
    ROLE_PURCHASE,
    ROLE_SALES,
    ensure_system_ledgers,
)
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.discount_distribution import (
    distribute_header_discount,
    distribute_header_discount_decimal,
)
from database.gst_report_dao import GSTReportDAO
from database.item_dao import ItemDAO
from database.ledger_dao import LedgerDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.settings_dao import SettingsDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.trial_balance_dao import TrialBalanceDAO
from database.unit_dao import UnitDAO
from screens.counter_sale import CounterSalePage, SalesBillReviewDialog
from screens.purchase_invoice import _InvoiceDialog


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


class TestDiscountDistributionMath(unittest.TestCase):
    def test_01_exact_proportion_100_300_disc_40(self):
        shares = distribute_header_discount([100.0, 300.0], 40.0)
        self.assertEqual(shares, [10.00, 30.00])
        self.assertAlmostEqual(sum(shares), 40.00, places=2)

    def test_02_odd_33_33_and_66_67_one_paisa_reconciliation(self):
        # 33.33 / 100.00 * 10 = 3.333 -> 3.33; 66.67 / 100.00 * 10 = 6.667 -> 6.67
        shares = distribute_header_discount([33.33, 66.67], 10.00)
        self.assertEqual(shares, [3.33, 6.67])
        self.assertEqual(sum(Decimal(str(s)) for s in shares), Decimal("10.00"))

        # Exact 1-paisa residual case: [33.33, 66.67] with disc 10.05
        # raw: 3.349665 -> 3.35, 6.700335 -> 6.70 (sum 10.05)
        # Three equal lines [100, 100, 100] with disc 10.00 -> 3.33, 3.33, 3.34
        shares_3 = distribute_header_discount_decimal([100, 100, 100], Decimal("10.00"))
        self.assertEqual(sum(shares_3), Decimal("10.00"))
        self.assertEqual(shares_3, [Decimal("3.33"), Decimal("3.33"), Decimal("3.34")])

        # Odd 33.33 / 66.67 with disc 1.00 -> raw 0.3333 & 0.6667 -> 0.33 & 0.67
        # With disc 1.01 -> raw 0.336633 (0.34) & 0.673367 (0.67) -> sum 1.01
        # With disc 3.00 on [33.33, 33.33, 33.34] -> raw 0.9999, 0.9999, 1.0002 -> sum 3.00
        # With disc 10.00 on [33.33, 66.67] -> 3.33 + 6.67 = 10.00
        # With disc 0.05 on [33.33, 66.67] -> raw 0.016665 (0.02), 0.033335 (0.03) -> 0.05
        # With disc 15.15 on [33.33, 66.67] -> raw 5.049495 (5.05), 10.100505 (10.10) -> 15.15
        # Force residual: disc 1.50 on [33.33, 66.67] -> raw 0.49995 (0.50), 1.00005 (1.00)
        # Force residual with [33.33, 66.67] and disc 0.03 -> raw 0.009999 (0.01), 0.020001 (0.02)
        # Force positive residual on [33.33, 66.67]: disc 10.00 vs [10, 10] with disc 0.01 -> [0.00, 0.01]
        shares_tiny = distribute_header_discount_decimal([33.33, 66.67], Decimal("0.01"))
        self.assertEqual(shares_tiny, [Decimal("0.00"), Decimal("0.01")])
        self.assertEqual(sum(shares_tiny), Decimal("0.01"))

    def test_03_zero_lines_negative_and_cap_to_total(self):
        self.assertEqual(distribute_header_discount([], 10.0), [])
        self.assertEqual(distribute_header_discount([100.0, 200.0], 0.0), [0.0, 0.0])
        self.assertEqual(distribute_header_discount([100.0, 200.0], -5.0), [0.0, 0.0])
        self.assertEqual(distribute_header_discount([0.0, 100.0, 0.0], 25.0), [0.0, 25.0, 0.0])

        capped = distribute_header_discount([50.0, 150.0], 250.0, cap_to_total=True)
        self.assertEqual(capped, [50.0, 150.0])
        self.assertEqual(sum(capped), 200.0)


class TestHeaderDiscountIntegration(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("test_hdr_disc_")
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

        self.company_id = CompanyDAO.insert("Test Co", "TC")
        self.unit_id = UnitDAO.insert("Strip")
        self.item_5 = ItemDAO.insert(
            item_name="DOLO 650",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="5",
            rate=20.0,
            mrp=30.0,
        )
        self.item_12 = ItemDAO.insert(
            item_name="AUGMENTIN 625",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="12",
            rate=100.0,
            mrp=200.0,
        )
        self.sup_mh = SupplierDAO.insert(
            "MH DIST", state="MAHARASHTRA", gstin="27ABCDE1234F1Z5"
        )
        self.sup_gj = SupplierDAO.insert(
            "GJ DIST", state="GUJARAT", gstin="24ABCDE1234F1Z8"
        )
        self.cust_mh = CustomerDAO.insert(
            "MH CARE", state="MAHARASHTRA", gstin="27PQRST5678L1Z3"
        )
        self.cust_gj = CustomerDAO.insert(
            "GJ CARE", state="GUJARAT", gstin="24PQRST5678L1Z9"
        )
        self.walkin_id = CustomerDAO.get_or_create_walkin()

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    @staticmethod
    def _ledger_nets(ref_type: str, ref_id: int) -> dict[int, float]:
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

    def test_01_purchase_header_discount_multiline_numeric_proof_and_tb(self):
        """2-item intra-state purchase (5% & 12% GST):
        Line 1: 5 packs @ 20.00 = 100.00 (5% GST)
        Line 2: 3 packs @ 100.00 = 300.00 (12% GST)
        Header bill_discount = 40.00 -> shares: Line 1 = 10.00, Line 2 = 30.00

        Before (bill_discount = 0):
          Line 1: taxable=100.00, gst=5.00 (CGST 2.50, SGST 2.50), net_rate=(100+5)/5 = 21.00
          Line 2: taxable=300.00, gst=36.00 (CGST 18.00, SGST 18.00), net_rate=(300+36)/3 = 112.00
          Header: total_amount=400.00, taxable=400.00, gst=41.00, net_amount=441.00

        After (bill_discount = 40.00):
          Line 1: share=10.00, taxable=90.00, gst=4.50 (CGST 2.25, SGST 2.25),
                  net_rate=(90.00+4.50)/5 = 18.90
          Line 2: share=30.00, taxable=270.00, gst=32.40 (CGST 16.20, SGST 16.20),
                  net_rate=(270.00+32.40)/3 = 100.80
          Header: total_amount=400.00, bill_discount=40.00, taxable=360.00,
                  gst=36.90 (CGST 18.45, SGST 18.45), net_amount=397.00 (raw 396.90 + round_off 0.10)
        """
        pid_before = PurchaseDAO.insert_invoice(
            voucher_no="PV-BEFORE",
            voucher_date="2026-06-01",
            voucher_time="10:00",
            purchase_type="Credit",
            supplier_id=self.sup_mh,
            invoice_no="INV-BEF",
            invoice_date="2026-06-01",
            invoice_net_amount=441.0,
            bill_discount=0.0,
            due_date="2026-07-01",
            total_amount=400.0,
            gst_amount=41.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=441.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_5, "pack_size": "10",
                    "pay_qty": 5.0, "free_qty": 0.0, "batch_no": "B-5-BEF",
                    "expiry": "2028-12-31", "rate": 20.0, "mrp": 30.0,
                    "discount": 0.0, "gst_percent": 5.0,
                    "gst_amount": 5.0, "amount": 100.0,
                    "purchase_rate": 21.0, "net_rate": 21.0, "pp": 42.86,
                },
                {
                    "item_id": self.item_12, "pack_size": "10",
                    "pay_qty": 3.0, "free_qty": 0.0, "batch_no": "B-12-BEF",
                    "expiry": "2028-12-31", "rate": 100.0, "mrp": 200.0,
                    "discount": 0.0, "gst_percent": 12.0,
                    "gst_amount": 36.0, "amount": 300.0,
                    "purchase_rate": 112.0, "net_rate": 112.0, "pp": 78.57,
                },
            ],
        )

        # After: UI dialog with bill_discount = 40.00
        dlg = _InvoiceDialog()
        self.addCleanup(dlg.close)
        dlg.supplier_combo.setCurrentIndex(dlg.supplier_combo.findData(self.sup_mh))
        dlg.invoice_no_edit.setText("INV-AFT")

        dlg._entry_bar.item_combo.setCurrentIndex(dlg._entry_bar.item_combo.findData(self.item_5))
        dlg._entry_bar.pay_qty_edit.setText("5")
        dlg._entry_bar.free_qty_edit.setText("0")
        dlg._entry_bar.batch_edit.setText("B-5-AFT")
        dlg._entry_bar.expiry_edit.setText("31-12-2028")
        dlg._entry_bar.rate_edit.setText("20.00")
        dlg._entry_bar.mrp_edit.setText("30.00")
        dlg._on_add_item()

        dlg._entry_bar.item_combo.setCurrentIndex(dlg._entry_bar.item_combo.findData(self.item_12))
        dlg._entry_bar.pay_qty_edit.setText("3")
        dlg._entry_bar.free_qty_edit.setText("0")
        dlg._entry_bar.batch_edit.setText("B-12-AFT")
        dlg._entry_bar.expiry_edit.setText("31-12-2028")
        dlg._entry_bar.rate_edit.setText("100.00")
        dlg._entry_bar.mrp_edit.setText("200.00")
        dlg._on_add_item()

        dlg.bill_disc_edit.setText("40.00")
        app.processEvents()

        self.assertEqual(dlg.total_amount_label.text(), "400.00")
        self.assertEqual(dlg.gst_label.text(), "36.90")
        self.assertEqual(dlg.round_off_edit.text(), "0.10")
        self.assertEqual(dlg.net_amt_label.text(), "397.00")

        dlg._on_save()
        self.assertTrue(dlg.was_saved)

        all_invs = [x for x in PurchaseDAO.get_all() if x["invoice_no"] == "INV-AFT"]
        self.assertEqual(len(all_invs), 1)
        pid_after = all_invs[0]["id"]

        inv_b = PurchaseDAO.get_by_id(pid_before)
        inv_a = PurchaseDAO.get_by_id(pid_after)
        items_b = PurchaseDAO.get_invoice_items(pid_before)
        items_a = PurchaseDAO.get_invoice_items(pid_after)

        # Before regression assertions
        self.assertEqual(inv_b["taxable_amount"], 400.00)
        self.assertEqual(inv_b["gst_amount"], 41.00)
        self.assertEqual(items_b[0]["net_rate"], 21.00)
        self.assertEqual(items_b[1]["net_rate"], 112.00)

        # After proportional header discount assertions
        self.assertEqual(inv_a["bill_discount"], 40.00)
        self.assertEqual(inv_a["taxable_amount"], 360.00)
        self.assertEqual(inv_a["cgst_amount"], 18.45)
        self.assertEqual(inv_a["sgst_amount"], 18.45)
        self.assertEqual(inv_a["gst_amount"], 36.90)
        self.assertEqual(inv_a["net_amount"], 397.00)

        self.assertEqual(items_a[0]["header_discount_share"], 10.00)
        self.assertEqual(items_a[0]["taxable_amount"], 90.00)
        self.assertEqual(items_a[0]["cgst_amount"], 2.25)
        self.assertEqual(items_a[0]["sgst_amount"], 2.25)
        self.assertEqual(items_a[0]["gst_amount"], 4.50)
        self.assertEqual(items_a[0]["net_rate"], 18.90)

        self.assertEqual(items_a[1]["header_discount_share"], 30.00)
        self.assertEqual(items_a[1]["taxable_amount"], 270.00)
        self.assertEqual(items_a[1]["cgst_amount"], 16.20)
        self.assertEqual(items_a[1]["sgst_amount"], 16.20)
        self.assertEqual(items_a[1]["gst_amount"], 32.40)
        self.assertEqual(items_a[1]["net_rate"], 100.80)

        self.assertAlmostEqual(
            sum(it["header_discount_share"] for it in items_a), 40.00, places=2
        )
        self.assertAlmostEqual(
            sum(it["taxable_amount"] for it in items_a), inv_a["taxable_amount"], places=2
        )
        self.assertAlmostEqual(
            sum(it["gst_amount"] for it in items_a), inv_a["gst_amount"], places=2
        )

        # Stock batch net_rate carries discounted net_rate
        batches_5 = {b["batch_no"]: b for b in StockDAO.get_stock_batches_for_item(self.item_5)}
        batches_12 = {b["batch_no"]: b for b in StockDAO.get_stock_batches_for_item(self.item_12)}
        self.assertEqual(batches_5["B-5-AFT"]["net_rate"], 18.90)
        self.assertEqual(batches_12["B-12-AFT"]["net_rate"], 100.80)

        # GSTReportDAO reconciles cleanly with purchase header
        gst_rep = GSTReportDAO.get_purchase_gst_report(invoice_no="INV-AFT")
        self.assertEqual(gst_rep["summary"]["total_taxable"], 360.00)
        self.assertEqual(gst_rep["summary"]["total_cgst"], 18.45)
        self.assertEqual(gst_rep["summary"]["total_sgst"], 18.45)
        self.assertEqual(gst_rep["summary"]["total_gst"], 36.90)

        # Trial Balance balanced (Dr == Cr)
        tb = TrialBalanceDAO.get_trial_balance("2026-12-31")
        self.assertTrue(tb["totals"]["balanced"])

    def test_02_sale_header_discount_multiline_numeric_proof_and_tb(self):
        """2-item intra-state sale (5% & 12% GST, MRP-inclusive):
        Line 1: DOLO 650 (5% GST), amt = 100.00
        Line 2: AUGMENTIN 625 (12% GST), amt = 300.00
        Header discount = 40.00 -> shares: Line 1 = 10.00, Line 2 = 30.00

        Discounted line nets:
          Line 1 net = 100.00 - 10.00 = 90.00 @ 5% inclusive
            taxable = 90 / 1.05 = 85.71, gst = 4.29 -> CGST 2.15, SGST 2.14
          Line 2 net = 300.00 - 30.00 = 270.00 @ 12% inclusive
            taxable = 270 / 1.12 = 241.07, gst = 28.93 -> CGST 14.47, SGST 14.46
        Header totals = exact sum of discounted lines:
          taxable = 326.78, CGST = 16.62, SGST = 16.60, total_gst = 33.22
          sum(taxable + gst) = 326.78 + 33.22 = 360.00 == discounted net (400 - 40)
        """
        conn = get_connection()
        try:
            b5 = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'SD-5', '2028-12-31', '10', 30.0, 20.0, 20.0, 200.0)",
                (self.item_5,),
            ).lastrowid
            b12 = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'SD-12', '2028-12-31', '10', 200.0, 120.0, 120.0, 200.0)",
                (self.item_12,),
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

        # Zero header discount baseline
        sid_zero = SalesDAO.insert_invoice(
            bill_no="CS-ZERO-1",
            sale_date="2026-06-05",
            sale_time="10:00",
            sale_type="Cash",
            customer_id=self.cust_mh,
            patient_name="BASE PAT",
            doctor_id=None,
            discount=0.0,
            paid_amount=400.0,
            total_amount=400.0,
            round_off=0.0,
            net_amount=400.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_5, "stock_batch_id": b5,
                    "pack_size": "10", "location": "", "batch_no": "SD-5",
                    "expiry": "2028-12-31", "mrp": 30.0, "sale_qty": 33.33,
                    "discount_amount": 0.0, "amount": 100.0,
                },
                {
                    "item_id": self.item_12, "stock_batch_id": b12,
                    "pack_size": "10", "location": "", "batch_no": "SD-12",
                    "expiry": "2028-12-31", "mrp": 200.0, "sale_qty": 15.0,
                    "discount_amount": 0.0, "amount": 300.0,
                },
            ],
        )
        hdr_zero = SalesDAO.get_by_id(sid_zero)
        items_zero = SalesDAO.get_invoice_items(sid_zero)
        self.assertEqual(items_zero[0]["taxable_amount"], 95.24)
        self.assertEqual(items_zero[1]["taxable_amount"], 267.86)
        self.assertEqual(hdr_zero["taxable_amount"], 363.10)
        self.assertEqual(hdr_zero["total_gst_amount"], 36.90)

        # Discounted sale via CounterSalePage UI
        page = CounterSalePage()
        self.addCleanup(page.deleteLater)
        page.show()
        app.processEvents()
        panel = page._sale_panel
        bar = panel._entry_bar

        panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(self.cust_mh))
        panel.patient_name_edit.setText("DISC PAT")

        # Line 1: Dolo 650 MRP 30 / 10 = 3/unit -> qty 10 = 30.00? Wait:
        # Use exact quantities giving 100.00 and 300.00 cleanly:
        # Dolo MRP 30 / 10 = 3.00 -> qty 30 = 90.00, or line discount:
        # Let's test via direct items with exact 100.00 and 300.00 in DAO AND UI with qty 10 @ 20 (200) + qty 10 @ 10 (100)?
        # In UI: Dolo qty 35 @ 3 = 105, disc 5 -> 100.00; Augmentin qty 15 @ 20 = 300.00!
        bar.item_combo.setCurrentIndex(bar.item_combo.findData(self.item_5))
        bar.batch_combo.setCurrentIndex(bar.batch_combo.findData(b5))
        bar.qty_edit.setText("35")
        bar.discount_edit.setText("5.00")
        bar.add_btn.click()

        bar.item_combo.setCurrentIndex(bar.item_combo.findData(self.item_12))
        bar.batch_combo.setCurrentIndex(bar.batch_combo.findData(b12))
        bar.qty_edit.setText("15")
        bar.discount_edit.setText("0.00")
        bar.add_btn.click()

        panel.bill_disc_edit.setText("40.00")
        panel.paid_edit.setText("360.00")
        app.processEvents()

        self.assertEqual(panel.total_amount_label.text(), "400.00")
        self.assertEqual(panel.net_amt_label.text(), "360.00")
        self.assertIn("Taxable: 326.78", panel._gst_summary_label.text())
        self.assertIn("CGST: 16.62", panel._gst_summary_label.text())
        self.assertIn("SGST: 16.60", panel._gst_summary_label.text())
        self.assertIn("Total GST: 33.22", panel._gst_summary_label.text())

        from unittest import mock
        with mock.patch.multiple(
            QMessageBox,
            warning=mock.DEFAULT,
            information=mock.DEFAULT,
            critical=mock.DEFAULT,
            question=mock.DEFAULT,
        ):
            dlg = SalesBillReviewDialog(panel, page)
            self.addCleanup(dlg.reject)
            dlg.show()
            app.processEvents()
            rpanel = dlg._panel
            rpanel.patient_name_edit.setText("DISC PAT")
            rpanel.bill_disc_edit.setText("40.00")
            rpanel.paid_edit.setText("360.00")
            app.processEvents()
            self.assertIn("Taxable: 326.78", rpanel._gst_summary_label.text())
            self.assertIn("CGST: 16.62", rpanel._gst_summary_label.text())
            self.assertIn("SGST: 16.60", rpanel._gst_summary_label.text())
            dlg._on_final_save()
            app.processEvents()
            self.assertTrue(rpanel.was_saved)

        disc_invs = [x for x in SalesDAO.get_all() if x["patient_name"] == "DISC PAT"]
        self.assertEqual(len(disc_invs), 1)
        sid_disc = disc_invs[0]["id"]
        hdr_d = SalesDAO.get_by_id(sid_disc)
        items_d = SalesDAO.get_invoice_items(sid_disc)

        self.assertEqual(hdr_d["discount"], 40.00)
        self.assertEqual(hdr_d["taxable_amount"], 326.78)
        self.assertEqual(hdr_d["cgst_amount"], 16.62)
        self.assertEqual(hdr_d["sgst_amount"], 16.60)
        self.assertEqual(hdr_d["igst_amount"], 0.00)
        self.assertEqual(hdr_d["total_gst_amount"], 33.22)
        self.assertEqual(hdr_d["net_amount"], 360.00)

        self.assertEqual(items_d[0]["discount_amount"], 5.00)
        self.assertEqual(items_d[0]["header_discount_share"], 10.00)
        self.assertEqual(items_d[0]["taxable_amount"], 85.71)
        self.assertEqual(items_d[0]["cgst_amount"], 2.15)
        self.assertEqual(items_d[0]["sgst_amount"], 2.14)

        self.assertEqual(items_d[1]["header_discount_share"], 30.00)
        self.assertEqual(items_d[1]["taxable_amount"], 241.07)
        self.assertEqual(items_d[1]["cgst_amount"], 14.47)
        self.assertEqual(items_d[1]["sgst_amount"], 14.46)

        self.assertAlmostEqual(
            sum(it["header_discount_share"] for it in items_d), 40.00, places=2
        )
        self.assertAlmostEqual(
            sum(it["taxable_amount"] + it["cgst_amount"] + it["sgst_amount"] + it["igst_amount"] for it in items_d),
            360.00,
            places=2,
        )

        # GSTReportDAO reconciles line sums with discounted invoice header
        gst_rep = GSTReportDAO.get_sales_gst_report(invoice_no=hdr_d["bill_no"])
        self.assertEqual(gst_rep["summary"]["total_taxable"], 326.78)
        self.assertEqual(gst_rep["summary"]["total_cgst"], 16.62)
        self.assertEqual(gst_rep["summary"]["total_sgst"], 16.60)
        self.assertEqual(gst_rep["summary"]["total_gst"], 33.22)
        self.assertEqual(gst_rep["summary"]["total_net"], 360.00)

        # Line-filtered GSTReportDAO uses discounted net_line_amount == 360.00
        gst_rep_5 = GSTReportDAO.get_sales_gst_report(
            invoice_no=hdr_d["bill_no"], gst_percent=5.0
        )
        self.assertEqual(gst_rep_5["summary"]["total_net"], 90.00)
        self.assertEqual(gst_rep_5["summary"]["total_taxable"], 85.71)

        # Trial Balance balanced (Dr == Cr)
        tb = TrialBalanceDAO.get_trial_balance("2026-12-31")
        self.assertTrue(tb["totals"]["balanced"])

    def test_03_odd_one_paisa_header_discount_on_purchase_and_sale_and_update(self):
        """Verify 33.33 / 66.67 and 100 / 100 / 100 1-paisa reconciliation in DB + TB."""
        pid = PurchaseDAO.insert_invoice(
            voucher_no="PV-ODD-1",
            voucher_date="2026-06-10",
            voucher_time="11:00",
            purchase_type="Credit",
            supplier_id=self.sup_gj,  # Inter-state IGST
            invoice_no="INV-ODD",
            invoice_date="2026-06-10",
            invoice_net_amount=102.0,
            bill_discount=10.00,
            due_date="2026-07-10",
            total_amount=100.0,
            gst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.10,
            net_amount=99.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_5, "pack_size": "10",
                    "pay_qty": 1.0, "free_qty": 0.0, "batch_no": "ODD-1",
                    "expiry": "2028-12-31", "rate": 33.33, "mrp": 50.0,
                    "discount": 0.0, "gst_percent": 5.0,
                    "gst_amount": 1.67, "amount": 33.33,
                    "purchase_rate": 35.00, "net_rate": 35.00, "pp": 42.86,
                },
                {
                    "item_id": self.item_12, "pack_size": "10",
                    "pay_qty": 1.0, "free_qty": 0.0, "batch_no": "ODD-2",
                    "expiry": "2028-12-31", "rate": 66.67, "mrp": 100.0,
                    "discount": 0.0, "gst_percent": 12.0,
                    "gst_amount": 8.00, "amount": 66.67,
                    "purchase_rate": 74.67, "net_rate": 74.67, "pp": 33.92,
                },
            ],
        )
        inv = PurchaseDAO.get_by_id(pid)
        items = PurchaseDAO.get_invoice_items(pid)
        self.assertEqual(items[0]["header_discount_share"], 3.33)
        self.assertEqual(items[1]["header_discount_share"], 6.67)
        self.assertEqual(items[0]["taxable_amount"], 30.00)
        self.assertEqual(items[1]["taxable_amount"], 60.00)
        self.assertEqual(inv["taxable_amount"], 90.00)
        self.assertEqual(inv["igst_amount"], 8.70)  # 30*5%=1.50 + 60*12%=7.20
        self.assertEqual(inv["cgst_amount"], 0.00)
        self.assertEqual(inv["sgst_amount"], 0.00)

        # Update invoice removing bill_discount -> restores pre-discount values
        PurchaseDAO.update_invoice(
            invoice_id=pid,
            voucher_no="PV-ODD-1",
            voucher_date="2026-06-10",
            voucher_time="11:00",
            purchase_type="Credit",
            supplier_id=self.sup_gj,
            invoice_no="INV-ODD",
            invoice_date="2026-06-10",
            invoice_net_amount=110.0,
            bill_discount=0.0,
            due_date="2026-07-10",
            total_amount=100.0,
            gst_amount=9.67,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.33,
            net_amount=110.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_5, "pack_size": "10",
                    "pay_qty": 1.0, "free_qty": 0.0, "batch_no": "ODD-1",
                    "expiry": "2028-12-31", "rate": 33.33, "mrp": 50.0,
                    "discount": 0.0, "gst_percent": 5.0,
                    "gst_amount": 1.67, "amount": 33.33,
                    "purchase_rate": 35.00, "net_rate": 35.00, "pp": 42.86,
                },
                {
                    "item_id": self.item_12, "pack_size": "10",
                    "pay_qty": 1.0, "free_qty": 0.0, "batch_no": "ODD-2",
                    "expiry": "2028-12-31", "rate": 66.67, "mrp": 100.0,
                    "discount": 0.0, "gst_percent": 12.0,
                    "gst_amount": 8.00, "amount": 66.67,
                    "purchase_rate": 74.67, "net_rate": 74.67, "pp": 33.92,
                },
            ],
        )
        inv_zero = PurchaseDAO.get_by_id(pid)
        items_zero = PurchaseDAO.get_invoice_items(pid)
        self.assertEqual(inv_zero["taxable_amount"], 100.00)
        self.assertEqual(inv_zero["igst_amount"], 9.67)
        self.assertEqual(items_zero[0]["header_discount_share"], 0.00)
        self.assertEqual(items_zero[1]["header_discount_share"], 0.00)
        self.assertEqual(items_zero[0]["net_rate"], 35.00)
        self.assertEqual(items_zero[1]["net_rate"], 74.67)

        # Inter-state sale with odd 10.00 discount over [100, 100, 100] -> 3.33, 3.33, 3.34
        b5_id = StockDAO.get_stock_batches_for_item(self.item_5)[0]["id"]
        b12_id = StockDAO.get_stock_batches_for_item(self.item_12)[0]["id"]
        sid = SalesDAO.insert_invoice(
            bill_no="CS-ODD-IGST",
            sale_date="2026-06-11",
            sale_time="12:00",
            sale_type="Credit",
            customer_id=self.cust_gj,
            patient_name="GJ ODD PAT",
            doctor_id=None,
            discount=10.0,
            paid_amount=0.0,
            total_amount=300.0,
            round_off=0.0,
            net_amount=290.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_5, "stock_batch_id": b5_id,
                    "pack_size": "10", "location": "", "batch_no": "ODD-1",
                    "expiry": "2028-12-31", "mrp": 50.0, "sale_qty": 2.0,
                    "discount_amount": 0.0, "amount": 100.0,
                },
                {
                    "item_id": self.item_12, "stock_batch_id": b12_id,
                    "pack_size": "10", "location": "", "batch_no": "ODD-2",
                    "expiry": "2028-12-31", "mrp": 100.0, "sale_qty": 1.0,
                    "discount_amount": 0.0, "amount": 100.0,
                },
                {
                    "item_id": self.item_12, "stock_batch_id": b12_id,
                    "pack_size": "10", "location": "", "batch_no": "ODD-2",
                    "expiry": "2028-12-31", "mrp": 100.0, "sale_qty": 1.0,
                    "discount_amount": 0.0, "amount": 100.0,
                },
            ],
        )
        s_hdr = SalesDAO.get_by_id(sid)
        s_items = SalesDAO.get_invoice_items(sid)
        self.assertEqual([it["header_discount_share"] for it in s_items], [3.33, 3.33, 3.34])
        self.assertAlmostEqual(sum(it["header_discount_share"] for it in s_items), 10.00, places=2)
        self.assertAlmostEqual(
            s_hdr["taxable_amount"] + s_hdr["total_gst_amount"], 290.00, places=2
        )
        self.assertEqual(s_hdr["cgst_amount"], 0.0)
        self.assertEqual(s_hdr["sgst_amount"], 0.0)
        self.assertGreater(s_hdr["igst_amount"], 0.0)
        self.assertTrue(TrialBalanceDAO.verify_balanced("2026-12-31"))

    def test_04_zero_header_discount_regression_byte_identical(self):
        """With bill_discount=0 and discount=0, every number matches pre-change behavior."""
        # Purchase with free_qty + line discount + bill_discount=0
        pid = PurchaseDAO.insert_invoice(
            voucher_no="PV-REG-0",
            voucher_date="2026-06-15",
            voucher_time="10:00",
            purchase_type="Credit",
            supplier_id=self.sup_mh,
            invoice_no="INV-REG-0",
            invoice_date="2026-06-15",
            invoice_net_amount=1567.0,
            bill_discount=0.0,
            due_date="2026-07-15",
            total_amount=1492.80,
            gst_amount=74.64,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=-0.44,
            net_amount=1567.0,
            remarks="",
            items=[{
                "item_id": self.item_5, "pack_size": "10",
                "pay_qty": 20.0, "free_qty": 4.0, "batch_no": "REG-B1",
                "expiry": "2028-12-31", "rate": 74.64, "mrp": 110.0,
                "discount": 0.0, "gst_percent": 5.0,
                "gst_amount": 74.64, "amount": 1492.80,
                "purchase_rate": 78.37, "net_rate": 65.31, "pp": 40.36,
            }],
        )
        inv = PurchaseDAO.get_by_id(pid)
        p_it = PurchaseDAO.get_invoice_items(pid)[0]
        self.assertEqual(inv["bill_discount"], 0.0)
        self.assertEqual(inv["taxable_amount"], 1492.80)
        self.assertEqual(inv["cgst_amount"], 37.32)
        self.assertEqual(inv["sgst_amount"], 37.32)
        self.assertEqual(inv["gst_amount"], 74.64)
        self.assertEqual(inv["net_amount"], 1567.00)
        self.assertEqual(p_it["header_discount_share"], 0.0)
        self.assertEqual(p_it["taxable_amount"], 1492.80)
        self.assertEqual(p_it["purchase_rate"], 78.37)
        self.assertEqual(p_it["net_rate"], 65.31)

        # Sale with discount=0 (Dolo qty 5 @ MRP 30/10 = 15.00 @ 5% inclusive)
        b_reg = StockDAO.get_stock_batches_for_item(self.item_5)[0]["id"]
        sid = SalesDAO.insert_invoice(
            bill_no="CS-REG-0",
            sale_date="2026-06-15",
            sale_time="12:00",
            sale_type="Cash",
            customer_id=self.walkin_id,
            patient_name="REG PAT",
            doctor_id=None,
            discount=0.0,
            paid_amount=15.0,
            total_amount=15.0,
            round_off=0.0,
            net_amount=15.0,
            remarks="",
            items=[{
                "item_id": self.item_5, "stock_batch_id": b_reg,
                "pack_size": "10", "location": "", "batch_no": "REG-B1",
                "expiry": "2028-12-31", "mrp": 30.0, "sale_qty": 5.0,
                "discount_amount": 0.0, "amount": 15.0,
            }],
        )
        s_hdr = SalesDAO.get_by_id(sid)
        s_it = SalesDAO.get_invoice_items(sid)[0]
        self.assertEqual(s_hdr["discount"], 0.0)
        self.assertEqual(s_hdr["taxable_amount"], 14.29)
        self.assertEqual(s_hdr["cgst_amount"], 0.36)
        self.assertEqual(s_hdr["sgst_amount"], 0.35)
        self.assertEqual(s_hdr["total_gst_amount"], 0.71)
        self.assertEqual(s_it["header_discount_share"], 0.0)
        self.assertEqual(s_it["taxable_amount"], 14.29)
        self.assertEqual(s_it["cgst_amount"], 0.36)
        self.assertEqual(s_it["sgst_amount"], 0.35)
        self.assertTrue(TrialBalanceDAO.verify_balanced("2026-12-31"))

    def test_05_purchase_percentage_header_discount_and_reset_in_ui(self):
        """Percentage bill discount (10% of 400 = 40) updates lines, and clearing to 0 restores."""
        dlg = _InvoiceDialog()
        self.addCleanup(dlg.close)
        dlg.supplier_combo.setCurrentIndex(dlg.supplier_combo.findData(self.sup_mh))
        dlg.invoice_no_edit.setText("INV-PCT")

        dlg._entry_bar.item_combo.setCurrentIndex(dlg._entry_bar.item_combo.findData(self.item_5))
        dlg._entry_bar.pay_qty_edit.setText("5")
        dlg._entry_bar.free_qty_edit.setText("0")
        dlg._entry_bar.batch_edit.setText("B-5-PCT")
        dlg._entry_bar.expiry_edit.setText("31-12-2028")
        dlg._entry_bar.rate_edit.setText("20.00")
        dlg._entry_bar.mrp_edit.setText("30.00")
        dlg._on_add_item()

        dlg._entry_bar.item_combo.setCurrentIndex(dlg._entry_bar.item_combo.findData(self.item_12))
        dlg._entry_bar.pay_qty_edit.setText("3")
        dlg._entry_bar.free_qty_edit.setText("0")
        dlg._entry_bar.batch_edit.setText("B-12-PCT")
        dlg._entry_bar.expiry_edit.setText("31-12-2028")
        dlg._entry_bar.rate_edit.setText("100.00")
        dlg._entry_bar.mrp_edit.setText("200.00")
        dlg._on_add_item()

        dlg.bill_disc_type_combo.setCurrentText("%")
        dlg.bill_discount_edit.setText("10")
        app.processEvents()
        self.assertEqual(dlg.gst_label.text(), "36.90")
        self.assertEqual(dlg.net_amt_label.text(), "397.00")
        self.assertEqual(dlg._item_rows[0].net_rate, 18.90)
        self.assertEqual(dlg._item_rows[1].net_rate, 100.80)

        # Reset back to 0 -> restores exact pre-discount rates and GST
        dlg.bill_discount_edit.setText("0")
        app.processEvents()
        self.assertEqual(dlg.gst_label.text(), "41.00")
        self.assertEqual(dlg.net_amt_label.text(), "441.00")
        self.assertEqual(dlg._item_rows[0].net_rate, 21.00)
        self.assertEqual(dlg._item_rows[1].net_rate, 112.00)


if __name__ == "__main__":
    unittest.main(verbosity=2)
