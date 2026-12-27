"""Tests for Upgraded GST Report (Input, Output, CN/DN, Rate Summary, GSTR-1, Net Payable, Excel/CSV)."""

from __future__ import annotations

import csv
import os
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import openpyxl
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication(sys.argv)

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import CreditNoteDAO
from database.customer_dao import CustomerDAO
from database.debit_note_dao import DebitNoteDAO
from database.gst_report_dao import GSTReportDAO
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.settings_dao import SettingsDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO
from screens.gst_report import GSTReportPage
from screens.schedule_reports import _get_store_lines
from ui import theme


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


class TestGSTReportUpgrade(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("test_gst_upg_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        init_database()
        ensure_system_ledgers()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()
        SettingsDAO.save_shop_profile(
            shop_name="SAMARTH MEDICAL",
            shop_address="RAHURI",
            shop_gstin="27AABCU9603R1ZM",
            shop_state="MAHARASHTRA",
            shop_state_code="27",
        )
        SettingsDAO.set_gst_on_free_qty(False)

        self.comp_a = CompanyDAO.insert("Cipla Ltd", "CIP")
        self.comp_b = CompanyDAO.insert("Sun Pharma", "SUN")
        self.unit_id = UnitDAO.insert("Strip")

        self.item_dolo = ItemDAO.insert(
            item_name="DOLO 650",
            unit_id=self.unit_id,
            company_id=self.comp_a,
            pack_size="10",
            tax_structure="5",
            rate=2.0,
            mrp=30.0,
        )
        self.item_calpol = ItemDAO.insert(
            item_name="CALPOL 500",
            unit_id=self.unit_id,
            company_id=self.comp_b,
            pack_size="10",
            tax_structure="12",
            rate=100.0,
            mrp=140.0,
        )

        self.sup_mh = SupplierDAO.insert(
            "MH DISTRIB", state="MAHARASHTRA", gstin="27ABCDE1234F1Z5"
        )
        self.sup_gj = SupplierDAO.insert(
            "GJ PHARMA", state="GUJARAT", gstin="24ABCDE1234F1Z8"
        )
        self.cust_b2b = CustomerDAO.insert(
            "CARE HOSPITAL", state="MAHARASHTRA", gstin="27PQRST5678L1Z3"
        )
        self.cust_b2c = CustomerDAO.insert(
            "RAM PATIL", state="MAHARASHTRA", gstin=""
        )
        self.tmp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp_dir.cleanup()
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    def _seed_sample_transactions(self) -> dict[str, int]:
        # 1. Purchase Intra MH: 10 strips Dolo @ 20 (taxable=200), 5% GST -> 10.00 GST (CGST 5.00 + SGST 5.00)
        p_intra = PurchaseDAO.insert_invoice(
            voucher_no="PV-001",
            voucher_date="2026-05-01",
            voucher_time="10:00",
            purchase_type="Credit",
            supplier_id=self.sup_mh,
            invoice_no="MH-INV-1",
            invoice_date="2026-05-01",
            invoice_net_amount=210.0,
            bill_discount=0.0,
            due_date="",
            total_amount=200.0,
            gst_amount=10.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=210.0,
            remarks="",
            items=[{
                "item_id": self.item_dolo,
                "pack_size": "10",
                "pay_qty": 10.0,
                "free_qty": 0.0,
                "batch_no": "DOLO-1",
                "expiry": "12/28",
                "rate": 20.0,
                "mrp": 30.0,
                "discount": 0.0,
                "gst_percent": 5.0,
                "taxable_amount": 200.0,
                "gst_amount": 10.0,
                "amount": 200.0,
                "purchase_rate": 21.0,
                "net_rate": 21.0,
                "pp": 20.0,
            }],
        )

        # 2. Purchase Inter GJ: 1 strip Calpol @ 100 (taxable=100), 12% GST -> IGST 12.00
        p_inter = PurchaseDAO.insert_invoice(
            voucher_no="PV-002",
            voucher_date="2026-05-02",
            voucher_time="11:00",
            purchase_type="Credit",
            supplier_id=self.sup_gj,
            invoice_no="GJ-INV-2",
            invoice_date="2026-05-02",
            invoice_net_amount=112.0,
            bill_discount=0.0,
            due_date="",
            total_amount=100.0,
            gst_amount=12.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=112.0,
            remarks="",
            items=[{
                "item_id": self.item_calpol,
                "pack_size": "10",
                "pay_qty": 10.0,
                "free_qty": 0.0,
                "batch_no": "CAL-1",
                "expiry": "12/28",
                "rate": 10.0,
                "mrp": 140.0,
                "discount": 0.0,
                "gst_percent": 12.0,
                "taxable_amount": 100.0,
                "gst_amount": 12.0,
                "amount": 100.0,
                "purchase_rate": 11.2,
                "net_rate": 11.2,
                "pp": 20.0,
            }],
        )

        conn = get_connection()
        try:
            b_dolo = int(
                conn.execute(
                    "SELECT id FROM stock_batches WHERE item_id = ?", (self.item_dolo,)
                ).fetchone()["id"]
            )
            b_calpol = int(
                conn.execute(
                    "SELECT id FROM stock_batches WHERE item_id = ?", (self.item_calpol,)
                ).fetchone()["id"]
            )
        finally:
            conn.close()

        # 3. Counter Sale B2B (with customer GSTIN): Calpol qty 10 @ MRP 140 = 140.00 @ 12% inclusive
        #    taxable = 125.00, CGST = 7.50, SGST = 7.50, Total GST = 15.00
        s_b2b = SalesDAO.insert_invoice(
            bill_no="BILL-B2B-1",
            sale_date="2026-05-05",
            sale_time="12:00",
            sale_type="Cash",
            customer_id=self.cust_b2b,
            patient_name="Hospital Ward",
            doctor_id=None,
            discount=0.0,
            paid_amount=140.0,
            total_amount=140.0,
            round_off=0.0,
            net_amount=140.0,
            remarks="",
            items=[{
                "item_id": self.item_calpol,
                "stock_batch_id": b_calpol,
                "pack_size": "10",
                "location": "",
                "batch_no": "CAL-1",
                "expiry": "12/28",
                "mrp": 140.0,
                "sale_qty": 10.0,
                "discount_amount": 0.0,
                "amount": 140.0,
            }],
        )

        # 4. Counter Sale B2C (no customer GSTIN): Dolo 650 qty 5 @ MRP 30/10 = 15.00 @ 5% inclusive
        #    taxable = 14.29, CGST = 0.36, SGST = 0.35, Total GST = 0.71
        s_b2c = SalesDAO.insert_invoice(
            bill_no="BILL-B2C-1",
            sale_date="2026-05-06",
            sale_time="14:00",
            sale_type="Cash",
            customer_id=self.cust_b2c,
            patient_name="Walkin Patient",
            doctor_id=None,
            discount=0.0,
            paid_amount=15.0,
            total_amount=15.0,
            round_off=0.0,
            net_amount=15.0,
            remarks="",
            items=[{
                "item_id": self.item_dolo,
                "stock_batch_id": b_dolo,
                "pack_size": "10",
                "location": "",
                "batch_no": "DOLO-1",
                "expiry": "12/28",
                "mrp": 30.0,
                "sale_qty": 5.0,
                "discount_amount": 0.0,
                "amount": 15.0,
            }],
        )

        # 5. Legacy old sale WITHOUT GST fields (taxable_amount IS NULL)
        conn = get_connection()
        try:
            old_sale_id = int(
                conn.execute(
                    """
                    INSERT INTO sales_invoices (
                        bill_no, sale_date, sale_time, sale_type, customer_id,
                        patient_name, discount, paid_amount, total_amount,
                        round_off, net_amount, remarks
                    ) VALUES ('OLD-1', '2026-05-07', '09:00', 'Cash', ?, 'Legacy Bill', 0, 100, 100, 0, 100, '')
                    """,
                    (self.cust_b2c,),
                ).lastrowid
            )
            conn.execute(
                """
                INSERT INTO sales_invoice_items (
                    sales_invoice_id, item_id, stock_batch_id, pack_size, location,
                    batch_no, expiry, mrp, sale_qty, discount_amount, amount
                ) VALUES (?, ?, ?, '10', '', 'DOLO-1', '12/28', 30.0, 2.0, 0.0, 100.0)
                """,
                (old_sale_id, self.item_dolo, b_dolo),
            )
            conn.commit()
        finally:
            conn.close()

        return {
            "p_intra": p_intra,
            "p_inter": p_inter,
            "s_b2b": s_b2b,
            "s_b2c": s_b2c,
            "old_sale": old_sale_id,
            "b_dolo": b_dolo,
            "b_calpol": b_calpol,
        }

    def test_01_full_gst_report_input_output_returns_net_and_legacy_separation(self):
        ids = self._seed_sample_transactions()

        # Credit note returning Dolo 15.00 @ 5% -> reverses Output CGST 0.36, SGST 0.35 (0.71)
        cn_id = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": "2026-05-08",
                "cn_date": "2026-05-08",
                "cn_type": "Customer",
                "customer_id": self.cust_b2c,
                "total_amount": 15.00,
                "add_to_ledger": True,
                "remarks": "Dolo return",
            },
            [{
                "item_id": self.item_dolo,
                "stock_batch_id": ids["b_dolo"],
                "batch_no": "DOLO-1",
                "expiry": "12/28",
                "pack_size": "10",
                "rate": 20.0,
                "mrp": 30.0,
                "return_qty": 5.0,
                "less_amount": 0.0,
                "amount": 15.00,
                "return_reason": "Return",
                "price_factor": 1.0,
            }],
        )
        # Debit note returning 50% of GJ purchase Calpol -> 56.00 @ 12% -> taxable 50.00, IGST 6.00
        dn_id = DebitNoteDAO.insert_debit_note(
            {
                "voucher_date": "2026-05-09",
                "dn_date": "2026-05-09",
                "dn_type": "Supplier",
                "supplier_id": self.sup_gj,
                "total_amount": 56.00,
                "add_to_ledger": True,
                "remarks": "Calpol return",
            },
            [{
                "item_id": self.item_calpol,
                "stock_batch_id": ids["b_calpol"],
                "batch_no": "CAL-1",
                "expiry": "12/28",
                "pack_size": "10",
                "rate": 11.2,
                "mrp": 140.0,
                "return_qty": 5.0,
                "free_qty": 0.0,
                "is_pack_qty": True,
                "less_amount": 0.0,
                "amount": 56.00,
                "return_reason": "Return",
                "price_factor": 1.0,
            }],
        )
        self.assertGreater(cn_id, 0)
        self.assertGreater(dn_id, 0)

        rep = GSTReportDAO.get_full_gst_report(from_date="2026-05-01", to_date="2026-05-31")

        # Purchase summary: taxable 200+100 = 300; CGST 5, SGST 5, IGST 12, Total 22
        ps = rep["purchase"]["summary"]
        self.assertEqual(ps["total_bills"], 2)
        self.assertEqual(ps["total_taxable"], 300.0)
        self.assertEqual(ps["total_cgst"], 5.0)
        self.assertEqual(ps["total_sgst"], 5.0)
        self.assertEqual(ps["total_igst"], 12.0)
        self.assertEqual(ps["total_gst"], 22.0)

        # Sales summary (ONLY the 2 recorded bills; old Rs 100 bill EXCLUDED!)
        ss = rep["sales"]["summary"]
        self.assertEqual(ss["total_bills"], 2)
        self.assertEqual(ss["total_taxable"], 139.29)  # 125.00 + 14.29
        self.assertEqual(ss["total_cgst"], 7.86)     # 7.50 + 0.36
        self.assertEqual(ss["total_sgst"], 7.85)     # 7.50 + 0.35
        self.assertEqual(ss["total_igst"], 0.0)
        self.assertEqual(ss["total_gst"], 15.71)

        leg = rep["sales"]["legacy_unrecorded"]
        self.assertEqual(leg["bill_count"], 1)
        self.assertEqual(leg["total_amount"], 100.0)

        # Net Output = Sales (7.86 CGST, 7.85 SGST) - CN (0.36 CGST, 0.35 SGST) = 7.50 CGST, 7.50 SGST
        # Net Input  = Purchase (5.00 CGST, 5.00 SGST, 12.00 IGST) - DN (6.00 IGST) = 5.00 CGST, 5.00 SGST, 6.00 IGST
        # Net Payable = Output - Input => CGST +2.50, SGST +2.50, IGST -6.00, Total -1.00
        np_d = rep["net_payable"]
        self.assertEqual(np_d["net_output"]["cgst"], 7.50)
        self.assertEqual(np_d["net_output"]["sgst"], 7.50)
        self.assertEqual(np_d["net_output"]["total_gst"], 15.00)
        self.assertEqual(np_d["net_input"]["cgst"], 5.00)
        self.assertEqual(np_d["net_input"]["sgst"], 5.00)
        self.assertEqual(np_d["net_input"]["igst"], 6.00)
        self.assertEqual(np_d["net_input"]["total_gst"], 16.00)
        self.assertEqual(np_d["cgst"], 2.50)
        self.assertEqual(np_d["sgst"], 2.50)
        self.assertEqual(np_d["igst"], -6.00)
        self.assertEqual(np_d["total"], -1.00)

        # Rate Summary includes standard slabs 0/5/12/18/28
        p_slabs = [r["gst_percent"] for r in rep["purchase"]["rate_summary"]]
        s_slabs = [r["gst_percent"] for r in rep["sales"]["rate_summary"]]
        for slab in (0.0, 5.0, 12.0, 18.0, 28.0):
            self.assertIn(slab, p_slabs)
            self.assertIn(slab, s_slabs)

        # GSTR-1 B2B + B2C
        g1 = rep["gstr1_summary"]
        self.assertTrue(g1["has_b2b"])
        self.assertEqual(g1["b2b_totals"]["bill_count"], 1)
        self.assertEqual(g1["b2b_totals"]["taxable_amount"], 125.00)
        self.assertEqual(g1["b2b_totals"]["total_gst"], 15.00)
        self.assertEqual(g1["b2c_totals"]["bill_count"], 1)
        self.assertEqual(g1["b2c_totals"]["taxable_amount"], 14.29)
        self.assertEqual(g1["b2c_totals"]["total_gst"], 0.71)

        # Filters: customer_id filter scopes sales to B2B only; supplier_id scopes purchase
        rep_cust = GSTReportDAO.get_full_gst_report(customer_id=self.cust_b2b)
        self.assertEqual(rep_cust["sales"]["summary"]["total_bills"], 1)
        self.assertEqual(rep_cust["purchase"]["summary"]["total_bills"], 0)
        self.assertEqual(rep_cust["sales"]["legacy_unrecorded"]["bill_count"], 0)

        rep_b2c_only = GSTReportDAO.get_full_gst_report(customer_id=self.cust_b2c)
        self.assertFalse(rep_b2c_only["gstr1_summary"]["has_b2b"])
        self.assertIn("B2C totals only", rep_b2c_only["gstr1_summary"]["notice"])
        self.assertEqual(rep_b2c_only["sales"]["legacy_unrecorded"]["bill_count"], 1)

    def test_02_legacy_unsplit_purchase_shows_not_recorded_never_invented(self):
        PurchaseDAO.insert_invoice(
            voucher_no="PV-LEG",
            voucher_date="2026-04-05",
            voucher_time="09:00",
            purchase_type="Credit",
            supplier_id=self.sup_mh,
            invoice_no="LEG-INV",
            invoice_date="2026-04-05",
            invoice_net_amount=105.0,
            bill_discount=0.0,
            due_date="",
            total_amount=100.0,
            gst_amount=5.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=105.0,
            remarks="",
            items=[{
                "item_id": self.item_dolo,
                "pack_size": "10",
                "pay_qty": 5.0,
                "free_qty": 0.0,
                "batch_no": "B-LEG",
                "expiry": "12/28",
                "rate": 20.0,
                "mrp": 30.0,
                "discount": 0.0,
                "gst_percent": 5.0,
                "gst_amount": 5.0,
                "amount": 100.0,
                "purchase_rate": 21.0,
                "net_rate": 21.0,
                "pp": 20.0,
            }],
            record_gst_split=False,
        )
        rep = GSTReportDAO.get_full_gst_report()
        p_row = rep["purchase"]["rows"][0]
        self.assertFalse(p_row["gst_split_recorded"])
        self.assertIsNone(p_row["cgst_amount"])
        self.assertIsNone(p_row["sgst_amount"])
        self.assertIsNone(p_row["igst_amount"])
        self.assertEqual(rep["purchase"]["summary"]["unsplit_lines_count"], 1)
        self.assertEqual(rep["purchase"]["summary"]["unsplit_gst_amount"], 5.0)
        self.assertEqual(rep["purchase"]["summary"]["total_cgst"], 0.0)

        page = GSTReportPage()
        try:
            self.assertEqual(page._table.item(0, 12).text(), "Not recorded")
            self.assertEqual(page._table.item(0, 13).text(), "Not recorded")
            self.assertEqual(page._table.item(0, 14).text(), "Not recorded")
        finally:
            page.close()

    def test_03_excel_and_csv_export_contents(self):
        self._seed_sample_transactions()
        rep = GSTReportDAO.get_full_gst_report()

        xlsx_path = os.path.join(self.tmp_dir.name, "gst_report.xlsx")
        csv_path = os.path.join(self.tmp_dir.name, "gst_report.csv")

        GSTReportDAO.export_gst_report_excel(rep, xlsx_path)
        GSTReportDAO.export_gst_report_csv(rep, csv_path)

        wb = openpyxl.load_workbook(xlsx_path, data_only=True)
        self.assertIn("Summary & Net Payable", wb.sheetnames)
        self.assertIn("Purchase GST (Input)", wb.sheetnames)
        self.assertIn("Sales GST (Output)", wb.sheetnames)
        self.assertIn("Rate Summary", wb.sheetnames)
        self.assertIn("GSTR-1 B2B & B2C", wb.sheetnames)
        ws_sal = wb["Sales GST (Output)"]
        sal_texts = "\n".join(
            str(c) for row in ws_sal.iter_rows(values_only=True) for c in row if c is not None
        )
        self.assertIn("CARE HOSPITAL", sal_texts)
        self.assertIn("27PQRST5678L1Z3", sal_texts)
        self.assertIn("GST not recorded (old bills): 1 bill(s)", sal_texts)
        wb.close()

        with open(csv_path, encoding="utf-8-sig") as fh:
            csv_rows = list(csv.reader(fh))
        flat = "\n".join(",".join(r) for r in csv_rows)
        self.assertIn("PURCHASE GST (INPUT)", flat)
        self.assertIn("SALES GST (OUTPUT)", flat)
        self.assertIn("GSTR-1 SUMMARY", flat)
        self.assertIn("GST not recorded (old sales bills)", flat)

    def test_04_ui_tabs_filters_day_night_and_schedule_header(self):
        self._seed_sample_transactions()
        page = GSTReportPage()
        try:
            page.resize(1366, 768)
            page.show()
            app.processEvents()

            self.assertEqual(page._table.rowCount(), 2)
            self.assertEqual(page._sales_table.rowCount(), 2)
            self.assertIn("1 old" if False else "1 bill(s)", page._legacy_notice_lbl.text())
            self.assertIn("Net Payable", page._net_labels["total"].text())
            self.assertEqual(page._rate_table.rowCount(), 5)
            self.assertEqual(page._sales_rate_table.rowCount(), 5)
            self.assertFalse(page._b2b_container.isHidden())
            page._tabs.setCurrentIndex(2)
            app.processEvents()
            self.assertTrue(page._b2b_container.isVisible())
            page._tabs.setCurrentIndex(0)
            app.processEvents()

            # Test Night -> Day refresh_theme without crashing
            orig = theme.theme_manager._mode
            try:
                theme.theme_manager._mode = "dark"
                page.refresh_theme()
                app.processEvents()
                theme.theme_manager._mode = "light"
                page.refresh_theme()
                app.processEvents()
            finally:
                theme.theme_manager._mode = orig
                page.refresh_theme()

            # Dynamic schedule header picks up Shop Profile
            self.assertEqual(_get_store_lines(), ("SAMARTH MEDICAL", "RAHURI"))
        finally:
            page.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
