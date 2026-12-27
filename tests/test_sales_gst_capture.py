"""Tests for Sales GST capture, Customer GSTIN, Warnings, and A6 Printing."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication, QMessageBox

app = QApplication.instance() or QApplication(sys.argv)

from database import auth, financial_year
from database import document_printing as printing
from database import pharmacy_a6_receipt as a6
from database import counter_sale_a6_bill as cs_a6
from database import duplicate_a6_cash_memo as dup_a6
from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.item_dao import ItemDAO
from database.sales_dao import SalesDAO
from database.settings_dao import SettingsDAO
from database.trial_balance_dao import TrialBalanceDAO
from database.unit_dao import UnitDAO
from screens.counter_sale import CounterSalePage, SalesBillReviewDialog
from screens.customer_master import _CustomerDialog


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


class TestSalesGSTCapture(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("test_sales_gst_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        init_database()
        ensure_system_ledgers()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()
        SettingsDAO.save_shop_profile(
            shop_name="SHREE SAMARTH MEDICAL AND GEN STORE",
            shop_gstin="27AABCU9603R1ZM",
            shop_state="MAHARASHTRA",
            shop_state_code="27",
        )

        self.company_id = CompanyDAO.insert("Test Pharma", "TP")
        self.unit_id = UnitDAO.insert("Strip")

        # Item with 5% GST ("5") — e.g. Dolo 650 MRP 30 / pack 10 => Rs 3/tab -> qty 5 = 15.00
        self.item_dolo = ItemDAO.insert(
            item_name="DOLO 650",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="5",
            rate=20.0,
            mrp=30.0,
        )
        # Item with 12% GST stored via full display string
        self.item_aug = ItemDAO.insert(
            item_name="AUGMENTIN 625",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="GST @ 12% (CGST-6% & SGST-6%)",
            rate=120.0,
            mrp=200.0,
        )
        # Empty-tax item (379-style missing tax structure)
        self.item_notax = ItemDAO.insert(
            item_name="HERBAL SYRUP",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="1",
            tax_structure="",
            rate=80.0,
            mrp=100.0,
        )

        conn = get_connection()
        try:
            self.batch_dolo = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'DOLO-B1', '12/28', '10', 30.0, 20.0, 20.0, 100.0)",
                (self.item_dolo,),
            ).lastrowid
            self.batch_aug = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'AUG-B1', '12/28', '10', 200.0, 120.0, 120.0, 100.0)",
                (self.item_aug,),
            ).lastrowid
            self.batch_notax = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'HERB-B1', '12/28', '1', 100.0, 80.0, 80.0, 100.0)",
                (self.item_notax,),
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

        self.cust_mh = CustomerDAO.insert(
            "MH RETAIL",
            state="MAHARASHTRA",
            gstin="27WXYZP1234Q1Z9",
        )
        self.cust_gj = CustomerDAO.insert(
            "GJ CLINIC",
            state="GUJARAT",
            gstin="24WXYZP1234Q1Z2",
        )
        self.walkin_id = CustomerDAO.get_or_create_walkin()
        self.tmp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp_dir.cleanup()
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    def test_01_customer_gstin_dao_and_dialog(self):
        # Verify DAO save, normalize, ledger tax_no sync, and legacy update preservation
        c = CustomerDAO.get_by_id(self.cust_mh)
        self.assertEqual(c["gstin"], "27WXYZP1234Q1Z9")
        self.assertEqual(c["ledger_tax_no"], "27WXYZP1234Q1Z9")

        CustomerDAO.update(
            self.cust_mh,
            "MH RETAIL UPDATED",
            state="MAHARASHTRA",
        )
        c_after = CustomerDAO.get_by_id(self.cust_mh)
        self.assertEqual(c_after["gstin"], "27WXYZP1234Q1Z9")

        dlg = _CustomerDialog()
        self.addCleanup(dlg.deleteLater)
        dlg._customer_name_edit.setText("NEW KA BUYER")
        dlg._gstin_edit.setText("gstin: 29abcde1234f1z5")
        self.assertEqual(dlg._state_edit.text(), "KARNATAKA")
        with mock.patch.object(QMessageBox, "warning"):
            dlg._on_save()
        self.assertTrue(dlg.was_saved)
        created = [r for r in CustomerDAO.get_all() if r["customer_name"] == "NEW KA BUYER"][0]
        self.assertEqual(created["gstin"], "29ABCDE1234F1Z5")

        # Invalid GSTIN format/state code must warn and not save
        dlg_bad = _CustomerDialog()
        self.addCleanup(dlg_bad.deleteLater)
        dlg_bad._customer_name_edit.setText("BAD GSTIN CUST")
        dlg_bad._gstin_edit.setText("INVALID-123")
        dlg_bad._state_edit.setText("MAHARASHTRA")
        with mock.patch.object(QMessageBox, "warning") as warn_mock:
            dlg_bad._on_save()
            self.assertTrue(warn_mock.called)
        self.assertFalse(dlg_bad.was_saved)

    def test_02_sales_dao_dolo_inclusive_gst_and_paisa_split(self):
        # Dolo 650 (5% GST): pack 10, MRP 30 -> unit MRP 3.00 -> qty 5 => amount 15.00
        # taxable = 15.00 / 1.05 = 14.2857 -> 14.29; gst = 15.00 - 14.29 = 0.71
        # Odd paisa split: CGST = 0.36 (ceil half), SGST = 0.35 -> 0.36 + 0.35 = 0.71 exact
        inv_id = SalesDAO.insert_invoice(
            bill_no="CS-DOLO-1",
            sale_date="2026-04-12",
            sale_time="10:30",
            sale_type="Cash",
            customer_id=self.walkin_id,
            patient_name="RAM PATIL",
            doctor_id=None,
            discount=0.0,
            paid_amount=15.0,
            total_amount=15.0,
            round_off=0.0,
            net_amount=15.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_dolo,
                    "stock_batch_id": self.batch_dolo,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "DOLO-B1",
                    "expiry": "12/28",
                    "mrp": 30.0,
                    "sale_qty": 5.0,
                    "discount_amount": 0.0,
                    "amount": 15.0,
                }
            ],
        )

        hdr = SalesDAO.get_by_id(inv_id)
        items = SalesDAO.get_invoice_items(inv_id)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["gst_percent"], 5.0, places=2)
        self.assertAlmostEqual(items[0]["taxable_amount"], 14.29, places=2)
        self.assertAlmostEqual(items[0]["cgst_amount"], 0.36, places=2)
        self.assertAlmostEqual(items[0]["sgst_amount"], 0.35, places=2)
        self.assertAlmostEqual(items[0]["igst_amount"], 0.0, places=2)

        self.assertAlmostEqual(hdr["taxable_amount"], 14.29, places=2)
        self.assertAlmostEqual(hdr["cgst_amount"], 0.36, places=2)
        self.assertAlmostEqual(hdr["sgst_amount"], 0.35, places=2)
        self.assertAlmostEqual(hdr["igst_amount"], 0.0, places=2)
        self.assertAlmostEqual(hdr["total_gst_amount"], 0.71, places=2)
        self.assertAlmostEqual(hdr["cgst_amount"] + hdr["sgst_amount"], hdr["total_gst_amount"], places=2)

        self.assertTrue(TrialBalanceDAO.verify_balanced(as_of_date="2026-12-31"))

    def test_03_inter_state_edit_recalculate_and_delete(self):
        # Intra-state 12% sale: qty 5 @ MRP 200 / pack 10 = Rs 100.00 -> taxable 89.29, gst 10.71 (5.36+5.35)
        inv_id = SalesDAO.insert_invoice(
            bill_no="CS-EDIT-1",
            sale_date="2026-04-12",
            sale_time="11:00",
            sale_type="Credit",
            customer_id=self.cust_mh,
            patient_name="SITA",
            doctor_id=None,
            discount=0.0,
            paid_amount=0.0,
            total_amount=100.0,
            round_off=0.0,
            net_amount=100.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_aug,
                    "stock_batch_id": self.batch_aug,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "AUG-B1",
                    "expiry": "12/28",
                    "mrp": 200.0,
                    "sale_qty": 5.0,
                    "discount_amount": 0.0,
                    "amount": 100.0,
                }
            ],
        )
        hdr = SalesDAO.get_by_id(inv_id)
        self.assertAlmostEqual(hdr["cgst_amount"], 5.36, places=2)
        self.assertAlmostEqual(hdr["sgst_amount"], 5.35, places=2)
        self.assertAlmostEqual(hdr["igst_amount"], 0.0, places=2)

        # Edit to Inter-state customer GJ CLINIC and qty 10 (amount 200) -> 12% IGST
        # 200 / 1.12 = 178.57 taxable, 21.43 IGST
        SalesDAO.update_invoice(
            invoice_id=inv_id,
            bill_no="CS-EDIT-1",
            sale_date="2026-04-12",
            sale_time="11:00",
            sale_type="Credit",
            customer_id=self.cust_gj,
            patient_name="SITA",
            doctor_id=None,
            discount=0.0,
            paid_amount=0.0,
            total_amount=200.0,
            round_off=0.0,
            net_amount=200.0,
            remarks="Updated inter-state",
            items=[
                {
                    "item_id": self.item_aug,
                    "stock_batch_id": self.batch_aug,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "AUG-B1",
                    "expiry": "12/28",
                    "mrp": 200.0,
                    "sale_qty": 10.0,
                    "discount_amount": 0.0,
                    "amount": 200.0,
                }
            ],
        )
        hdr_after = SalesDAO.get_by_id(inv_id)
        self.assertAlmostEqual(hdr_after["taxable_amount"], 178.57, places=2)
        self.assertAlmostEqual(hdr_after["cgst_amount"], 0.0, places=2)
        self.assertAlmostEqual(hdr_after["sgst_amount"], 0.0, places=2)
        self.assertAlmostEqual(hdr_after["igst_amount"], 21.43, places=2)
        self.assertAlmostEqual(hdr_after["total_gst_amount"], 21.43, places=2)
        self.assertTrue(TrialBalanceDAO.verify_balanced(as_of_date="2026-12-31"))

        # Delete removes invoice + reverses active GST ledger postings
        SalesDAO.delete_invoice(inv_id)
        self.assertIsNone(SalesDAO.get_by_id(inv_id))
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT COALESCE(SUM(debit), 0) - COALESCE(SUM(credit), 0) "
                "FROM ledger_transactions WHERE reference_type='COUNTER_SALE' AND reference_id=?",
                (inv_id,),
            ).fetchone()
            self.assertAlmostEqual(float(row[0] or 0.0), 0.0, places=2)
        finally:
            conn.close()
        self.assertTrue(TrialBalanceDAO.verify_balanced(as_of_date="2026-12-31"))

    def test_04_counter_sale_ui_warning_and_review_save(self):
        with mock.patch.multiple(
            QMessageBox,
            warning=mock.DEFAULT,
            information=mock.DEFAULT,
            critical=mock.DEFAULT,
            question=mock.DEFAULT,
        ):
            page = CounterSalePage()
            self.addCleanup(page.deleteLater)
            page.show()
            app.processEvents()
            panel = page._sale_panel
            bar = panel._entry_bar

            # 1. Add empty-tax item -> warning "Tax not set for HERBAL SYRUP" visible
            bar.item_combo.setCurrentIndex(bar.item_combo.findData(self.item_notax))
            bar.batch_combo.setCurrentIndex(bar.batch_combo.findData(self.batch_notax))
            bar.qty_edit.setText("1")
            bar.add_btn.click()
            app.processEvents()

            self.assertFalse(panel._tax_warning_label.isHidden())
            self.assertIn("Tax not set for HERBAL SYRUP", panel._tax_warning_label.text())
            self.assertIn("Taxable: 100.00", panel._gst_summary_label.text())
            self.assertIn("Total GST: 0.00", panel._gst_summary_label.text())

            # 2. Add Dolo 650 qty 5 -> cumulative Taxable 114.29, CGST 0.36, SGST 0.35
            bar.item_combo.setCurrentIndex(bar.item_combo.findData(self.item_dolo))
            bar.batch_combo.setCurrentIndex(bar.batch_combo.findData(self.batch_dolo))
            bar.qty_edit.setText("5")
            bar.add_btn.click()
            app.processEvents()

            self.assertIn("Tax not set for HERBAL SYRUP", panel._tax_warning_label.text())
            self.assertIn("Taxable: 114.29", panel._gst_summary_label.text())
            self.assertIn("CGST: 0.36", panel._gst_summary_label.text())
            self.assertIn("SGST: 0.35", panel._gst_summary_label.text())

            # 3. Open Sales Bill Review Dialog -> warning and GST breakup preserved
            dlg = SalesBillReviewDialog(panel, page)
            self.addCleanup(dlg.reject)
            dlg.show()
            app.processEvents()

            rpanel = dlg._panel
            self.assertFalse(rpanel._tax_warning_label.isHidden())
            self.assertIn("Tax not set for HERBAL SYRUP", rpanel._tax_warning_label.text())

            # Switch customer to inter-state GJ CLINIC inside Review Dialog -> updates to IGST
            rpanel.customer_combo.setCurrentIndex(rpanel.customer_combo.findData(self.cust_gj))
            app.processEvents()
            self.assertIn("IGST: 0.71", rpanel._gst_summary_label.text())

            # Save from review dialog -> persists inter-state GST to DB
            rpanel.patient_name_edit.setText("GITA RAO")
            dlg._on_final_save()
            app.processEvents()

            all_invs = SalesDAO.get_all()
            self.assertEqual(len(all_invs), 1)
            saved = SalesDAO.get_by_id(all_invs[0]["id"])
            self.assertAlmostEqual(saved["taxable_amount"], 114.29, places=2)
            self.assertAlmostEqual(saved["cgst_amount"], 0.0, places=2)
            self.assertAlmostEqual(saved["sgst_amount"], 0.0, places=2)
            self.assertAlmostEqual(saved["igst_amount"], 0.71, places=2)
            self.assertAlmostEqual(saved["total_gst_amount"], 0.71, places=2)
            self.assertTrue(TrialBalanceDAO.verify_balanced(as_of_date="2026-12-31"))

    def test_05_a6_printing_gst_and_legacy_honesty(self):
        # 1. GST bill prints Shop GSTIN, Cust GSTIN, Taxable/CGST/SGST cleanly
        inv_id = SalesDAO.insert_invoice(
            bill_no="CS-PRT-1",
            sale_date="2026-04-12",
            sale_time="12:00",
            sale_type="Cash",
            customer_id=self.cust_mh,
            patient_name="PRINT PAT",
            doctor_id=None,
            discount=0.0,
            paid_amount=15.0,
            total_amount=15.0,
            round_off=0.0,
            net_amount=15.0,
            remarks="",
            items=[
                {
                    "item_id": self.item_dolo,
                    "stock_batch_id": self.batch_dolo,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "DOLO-B1",
                    "expiry": "12/28",
                    "mrp": 30.0,
                    "sale_qty": 5.0,
                    "discount_amount": 0.0,
                    "amount": 15.0,
                }
            ],
        )

        # Portrait A6 receipt (pharmacy_a6_receipt)
        pages, rec = a6.build_sale_pages(inv_id, "Sales Bill")
        self.assertEqual(a6.overlapping_runs(pages[0]), [])
        preview = a6.preview_pharmacy_a6_bill(inv_id, "Sales Bill")
        self.assertIn("27AABCU9603R1ZM", preview)
        self.assertIn("27WXYZP1234Q1Z9", preview)
        self.assertIn("Taxable: 14.29", preview)
        self.assertIn("CGST: 0.36", preview)
        self.assertIn("SGST: 0.35", preview)

        # Landscape A6 Counter Sale PDF (counter_sale_a6_bill + duplicate_a6_cash_memo)
        cs_pages = cs_a6.paginate_counter_sale_bill(inv_id)
        drawn: list[str] = []
        orig_bold = dup_a6._draw_bold_text
        def _capture(*args, **kwargs):
            text = kwargs.get("text") if "text" in kwargs else (args[5] if len(args) > 5 else "")
            drawn.append(str(text))
            return orig_bold(*args, **kwargs)

        with mock.patch("database.duplicate_a6_cash_memo._draw_bold_text", side_effect=_capture):
            dup_a6.render_a6_cash_memo_pixmap(cs_pages[0], dpi=150.0)
        joined = "\n".join(drawn)
        self.assertIn("27AABCU9603R1ZM", joined)
        self.assertIn("27WXYZP1234Q1Z9", joined)
        self.assertIn("Taxable: 14.29", joined)
        self.assertIn("CGST: 0.36", joined)
        self.assertIn("SGST: 0.35", joined)

        out_pdf = Path(self.tmp_dir.name) / "cs_a6.pdf"
        cs_a6.generate_counter_sale_pdf(inv_id, str(out_pdf))
        self.assertTrue(out_pdf.exists() and out_pdf.stat().st_size > 1000)

        # Document printing helper (delegates Sales Bill to A6 receipt + fallback line builder)
        rec_full = SalesDAO.get_by_id(inv_id)
        itms_full = SalesDAO.get_invoice_items(inv_id)
        txt_doc = printing.preview_document("Sales Bill", rec_full, itms_full)
        self.assertIn("GSTIN: 27AABCU9603R1ZM", txt_doc)
        self.assertIn("Cust GSTIN : 27WXYZP1234Q1Z9", txt_doc)
        self.assertIn("Taxable: 14.29", txt_doc)
        lines_doc = "\n".join(printing._document_lines("Sales Bill", rec_full, itms_full))
        self.assertIn("Shop GSTIN: 27AABCU9603R1ZM", lines_doc)
        self.assertIn("Customer GSTIN: 27WXYZP1234Q1Z9", lines_doc)
        self.assertIn("Taxable Amount: 14.29", lines_doc)

        # 2. Legacy bill (NULL GST fields) prints honestly with ZERO invented GST
        conn = get_connection()
        try:
            leg_id = conn.execute(
                "INSERT INTO sales_invoices (bill_no, sale_date, sale_time, sale_type, customer_id, "
                "patient_name, discount, paid_amount, total_amount, round_off, net_amount, remarks) "
                "VALUES ('OLD-1', '2025-10-01', '10:00', 'Cash', ?, 'OLD PAT', 0, 50, 50, 0, 50, '')",
                (self.walkin_id,),
            ).lastrowid
            conn.execute(
                "INSERT INTO sales_invoice_items (sales_invoice_id, item_id, stock_batch_id, pack_size, "
                "location, batch_no, expiry, mrp, sale_qty, discount_amount, amount) "
                "VALUES (?, ?, ?, '10', '', 'DOLO-B1', '12/28', 30.0, 5.0, 0, 50.0)",
                (leg_id, self.item_dolo, self.batch_dolo),
            )
            conn.commit()
        finally:
            conn.close()

        leg_preview = a6.preview_pharmacy_a6_bill(leg_id, "Sales Bill")
        self.assertNotIn("Taxable:", leg_preview)
        self.assertNotIn("CGST:", leg_preview)
        self.assertNotIn("SGST:", leg_preview)


if __name__ == "__main__":
    unittest.main()
