"""Tests for GST Composition Mode (Item 8).

Covers:
1. Shop settings & immutable gst_mode_logs audit log + ShopSettingsPage UI + live listeners.
2. Composition sales (0% GST, no empty-tax warning, Bill of Supply A6 printing across
   pharmacy_a6_receipt / counter_sale_a6_bill / duplicate_a6_cash_memo / document_printing,
   zero Output GST postings, balanced Trial Balance).
3. Composition purchases (NetRate includes GST, zero Input CGST/SGST/IGST ledger debits,
   0 eligible ITC in GSTReportDAO net payable, balanced Trial Balance).
4. Regular mode completely unchanged (Dolo 5% -> 14.29 + 0.36 + 0.35; regular purchase ->
   Input CGST/SGST debits & claimed ITC).
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QApplication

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
    ROLE_SALES,
    ensure_system_ledgers,
)
from database.accounting_posting import SOURCE_COUNTER_SALE, SOURCE_PURCHASE_INVOICE
from database.auth import create_first_admin, ensure_auth_schema, session
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.counter_sale_a6_bill import (
    generate_counter_sale_pdf,
    paginate_counter_sale_bill,
    print_counter_sale_bill,
)
from database.customer_dao import CustomerDAO
from database.document_printing import preview_document
from database.duplicate_a6_cash_memo import render_a6_cash_memo_pixmap
from database.financial_year import ensure_default_financial_year
from database.gst_report_dao import GSTReportDAO
from database.item_dao import ItemDAO
from database.ledger_dao import LedgerDAO
from database.pharmacy_a6_receipt import (
    PHARMACY_A6,
    build_layout,
    generate_pharmacy_a6_bill,
    preview_pharmacy_a6_bill,
)
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.settings_dao import GST_MODE_COMPOSITION, GST_MODE_REGULAR, SettingsDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.trial_balance_dao import TrialBalanceDAO
from database.unit_dao import UnitDAO


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _ledger_totals_for_ref(reference_type: str, reference_id: int) -> dict[str, tuple[float, float]]:
    """Return {system_role: (sum_debit, sum_credit)} for ledger_transactions of a voucher."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT COALESCE(al.system_role, '') AS role,
                   SUM(lt.debit) AS dr,
                   SUM(lt.credit) AS cr
            FROM ledger_transactions lt
            JOIN account_ledgers al ON al.id = lt.ledger_id
            WHERE lt.reference_type = ? AND lt.reference_id = ?
            GROUP BY al.system_role
            """,
            (reference_type, reference_id),
        ).fetchall()
        return {
            str(r["role"]): (round(float(r["dr"] or 0.0), 2), round(float(r["cr"] or 0.0), 2))
            for r in rows
        }
    finally:
        conn.close()


class _CompositionBaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_db = os.environ.get("PHARMACY_DB")
        self._tmp_dir = tempfile.mkdtemp(prefix="comp_mode_")
        self._db_path = os.path.join(self._tmp_dir, "pharmacy_test.db")
        os.environ["PHARMACY_DB"] = self._db_path

        session.logout()
        init_database()
        ensure_auth_schema()
        ensure_default_financial_year()
        ensure_system_ledgers()

        create_first_admin("comp_admin", "StrongPass@123")
        session.login("comp_admin", "StrongPass@123")

        SettingsDAO.save_shop_profile(
            shop_name="Sunrise Medicals",
            shop_address="12 MG Road, Pune",
            shop_phone="9876543210",
            shop_gstin="27AABCS1234F1Z5",
            shop_state="MAHARASHTRA",
            shop_state_code="27",
            shop_licence="MH-PZ2-10001",
            shop_jurisdiction="Pune",
            gst_mode=GST_MODE_REGULAR,
            user_name="comp_admin",
        )

    def tearDown(self) -> None:
        session.logout()
        if self._orig_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self._orig_db
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def _seed_catalog(self) -> dict[str, int]:
        comp_id = CompanyDAO.insert("Micro Labs", "MICR")
        unit_id = UnitDAO.insert("STRIP")
        sup_id = SupplierDAO.insert(
            "Apex Pharma Distributors",
            state="MAHARASHTRA",
            gstin="27AABCA9999K1Z2",
        )
        cust_id = CustomerDAO.insert(
            "Ramesh Kulkarni",
            address="45 FC Road, Pune",
            state="MAHARASHTRA",
        )
        dolo_id = ItemDAO.insert(
            item_name="Dolo 650mg",
            unit_id=unit_id,
            company_id=comp_id,
            pack_size="10",
            tax_structure="5%",
            rate=20.0,
            mrp=30.0,
        )
        plain_id = ItemDAO.insert(
            item_name="Bandage Roll",
            unit_id=unit_id,
            company_id=comp_id,
            pack_size="1",
            tax_structure="",
            rate=18.0,
            mrp=25.0,
        )
        high_tax_id = ItemDAO.insert(
            item_name="Vitamin Drops",
            unit_id=unit_id,
            company_id=comp_id,
            pack_size="1",
            tax_structure="12%",
            rate=100.0,
            mrp=140.0,
        )

        # Opening regular purchase stock for Dolo & Bandage so sales have batches
        PurchaseDAO.insert_invoice(
            voucher_no="2026-2027-0001",
            voucher_date="2026-06-01",
            voucher_time="10:00:00",
            purchase_type="Cash",
            supplier_id=sup_id,
            invoice_no="OPEN-01",
            invoice_date="2026-06-01",
            invoice_net_amount=228.0,
            bill_discount=0.0,
            due_date="",
            total_amount=218.0,
            gst_amount=10.0,
            taxable_amount=218.0,
            cgst_amount=5.0,
            sgst_amount=5.0,
            igst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=228.0,
            round_off=0.0,
            net_amount=228.0,
            remarks="Opening stock",
            is_composition=False,
            items=[
                {
                    "item_id": dolo_id,
                    "pack_size": "10",
                    "pay_qty": 100.0,
                    "free_qty": 0.0,
                    "batch_no": "DOLO-B1",
                    "expiry": "2028-12",
                    "rate": 20.0,
                    "mrp": 30.0,
                    "discount": 0.0,
                    "gst_percent": 5.0,
                    "taxable_amount": 200.0,
                    "cgst_amount": 5.0,
                    "sgst_amount": 5.0,
                    "igst_amount": 0.0,
                    "gst_amount": 10.0,
                    "amount": 200.0,
                    "purchase_rate": 2.0,
                    "net_rate": 2.0,
                    "pp": 2.0,
                },
                {
                    "item_id": plain_id,
                    "pack_size": "1",
                    "pay_qty": 20.0,
                    "free_qty": 0.0,
                    "batch_no": "BND-B1",
                    "expiry": "2028-12",
                    "rate": 18.0,
                    "mrp": 25.0,
                    "discount": 0.0,
                    "gst_percent": 0.0,
                    "taxable_amount": 18.0,
                    "cgst_amount": 0.0,
                    "sgst_amount": 0.0,
                    "igst_amount": 0.0,
                    "gst_amount": 0.0,
                    "amount": 18.0,
                    "purchase_rate": 18.0,
                    "net_rate": 18.0,
                    "pp": 18.0,
                },
            ],
        )
        return {
            "comp_id": comp_id,
            "unit_id": unit_id,
            "sup_id": sup_id,
            "cust_id": cust_id,
            "dolo_id": dolo_id,
            "plain_id": plain_id,
            "high_tax_id": high_tax_id,
        }


class TestCompositionModeAuditAndUI(_CompositionBaseTest):
    def test_01_mode_switch_audit_log_immutable_and_settings_ui(self) -> None:
        self.assertEqual(SettingsDAO.get_gst_mode(), GST_MODE_REGULAR)
        self.assertFalse(SettingsDAO.is_composition_mode())
        self.assertEqual(SettingsDAO.get_gst_mode_logs(), [])

        # Regular -> Composition uses logged-in user by default
        new_mode = SettingsDAO.set_gst_mode(GST_MODE_COMPOSITION)
        self.assertEqual(new_mode, GST_MODE_COMPOSITION)
        self.assertTrue(SettingsDAO.is_composition_mode())
        self.assertEqual(SettingsDAO.get_shop_profile()["gst_mode"], GST_MODE_COMPOSITION)

        logs = SettingsDAO.get_gst_mode_logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["old_mode"], GST_MODE_REGULAR)
        self.assertEqual(logs[0]["new_mode"], GST_MODE_COMPOSITION)
        self.assertEqual(logs[0]["user_name"], "comp_admin")
        self.assertTrue(logs[0]["switched_at"])

        # Same-mode call should not log a duplicate entry
        SettingsDAO.set_gst_mode(GST_MODE_COMPOSITION)
        self.assertEqual(len(SettingsDAO.get_gst_mode_logs()), 1)

        # Composition -> Regular logs a second entry cleanly
        SettingsDAO.save_shop_profile(gst_mode=GST_MODE_REGULAR, user_name="ca_reviewer")
        self.assertFalse(SettingsDAO.is_composition_mode())
        logs = SettingsDAO.get_gst_mode_logs()
        self.assertEqual(len(logs), 2)
        self.assertEqual(logs[0]["old_mode"], GST_MODE_COMPOSITION)
        self.assertEqual(logs[0]["new_mode"], GST_MODE_REGULAR)
        self.assertEqual(logs[0]["user_name"], "ca_reviewer")

        # Audit log immutability triggers prevent UPDATE and DELETE
        conn = get_connection()
        try:
            with self.assertRaises((sqlite3.IntegrityError, sqlite3.OperationalError, sqlite3.DatabaseError)):
                conn.execute("UPDATE gst_mode_logs SET new_mode = 'REGULAR'")
            with self.assertRaises((sqlite3.IntegrityError, sqlite3.OperationalError, sqlite3.DatabaseError)):
                conn.execute("DELETE FROM gst_mode_logs")
            cnt = conn.execute("SELECT COUNT(*) FROM gst_mode_logs").fetchone()[0]
            self.assertEqual(cnt, 2)
        finally:
            conn.close()

        # ShopSettingsPage dropdown & switch history UI
        _get_qapp()
        from screens.shop_settings import ShopSettingsPage

        page = ShopSettingsPage()
        try:
            self.assertEqual(page.gst_mode_combo.currentData(), GST_MODE_REGULAR)
            self.assertEqual(page.mode_history_table.rowCount(), 2)
            comp_idx = page.gst_mode_combo.findData(GST_MODE_COMPOSITION)
            self.assertGreaterEqual(comp_idx, 0)
            page.gst_mode_combo.setCurrentIndex(comp_idx)
            self.assertTrue(page._on_save())
            self.assertTrue(SettingsDAO.is_composition_mode())
            self.assertEqual(page.mode_history_table.rowCount(), 3)
            self.assertEqual(page.mode_history_table.item(0, 1).text(), "comp_admin")
            self.assertEqual(page.mode_history_table.item(0, 2).text(), "REGULAR")
            self.assertEqual(page.mode_history_table.item(0, 3).text(), "COMPOSITION")
        finally:
            page.close()
            page.deleteLater()
            QApplication.processEvents()

    def test_02_live_listeners_update_counter_sale_and_purchase_ui(self) -> None:
        _get_qapp()
        from screens.counter_sale import CounterSalePage
        from screens.purchase_invoice import _InvoiceDialog

        self._seed_catalog()
        sale_page = CounterSalePage()
        pur_dlg = _InvoiceDialog()
        try:
            # Initially Regular
            self.assertNotIn("Composition Mode", sale_page._sale_panel._gst_summary_label.text())
            self.assertNotIn("Composition Mode", pur_dlg.gst_split_label.text())

            # Switch to Composition -> listeners update both open UIs automatically
            SettingsDAO.set_gst_mode(GST_MODE_COMPOSITION, user_name="comp_admin")
            QApplication.processEvents()

            self.assertEqual(
                sale_page._sale_panel._gst_summary_label.text(),
                "Composition Mode — Bill of Supply (No GST)",
            )
            self.assertEqual(sale_page._sale_panel._tax_warning_label.text(), "")
            self.assertIn(
                "Composition Mode — GST included in Cost (No ITC)",
                pur_dlg.gst_split_label.text(),
            )
        finally:
            sale_page.close()
            sale_page.deleteLater()
            pur_dlg.close()
            pur_dlg.deleteLater()
            QApplication.processEvents()


class TestCompositionSalesAndPrinting(_CompositionBaseTest):
    def test_01_composition_sale_zero_gst_bill_of_supply_pdf_and_tb_balanced(self) -> None:
        data = self._seed_catalog()
        SettingsDAO.set_gst_mode(GST_MODE_COMPOSITION, user_name="comp_admin")

        dolo_batch = StockDAO.get_stock_batches_for_item(data["dolo_id"])[0]
        plain_batch = StockDAO.get_stock_batches_for_item(data["plain_id"])[0]

        # Sale in Composition mode: Dolo 5% (5 tabs = 15.00) + Bandage blank tax (1 = 25.00) -> 40.00
        sale_id = SalesDAO.insert_invoice(
            bill_no="CS-COMP-001",
            sale_date="2026-06-05",
            sale_time="11:15:00",
            sale_type="Cash",
            customer_id=data["cust_id"],
            patient_name="Ramesh Kulkarni",
            doctor_id=None,
            discount=0.0,
            paid_amount=40.0,
            total_amount=40.0,
            round_off=0.0,
            net_amount=40.0,
            remarks="Composition bill",
            items=[
                {
                    "item_id": data["dolo_id"],
                    "stock_batch_id": dolo_batch["id"],
                    "pack_size": "10",
                    "batch_no": dolo_batch["batch_no"],
                    "expiry": dolo_batch["expiry"],
                    "mrp": 30.0,
                    "sale_qty": 5.0,
                    "discount_amount": 0.0,
                    "amount": 15.0,
                },
                {
                    "item_id": data["plain_id"],
                    "stock_batch_id": plain_batch["id"],
                    "pack_size": "1",
                    "batch_no": plain_batch["batch_no"],
                    "expiry": plain_batch["expiry"],
                    "mrp": 25.0,
                    "sale_qty": 1.0,
                    "discount_amount": 0.0,
                    "amount": 25.0,
                },
            ],
        )

        hdr = SalesDAO.get_by_id(sale_id)
        items = SalesDAO.get_invoice_items(sale_id)
        self.assertEqual(hdr["is_composition"], 1)
        self.assertAlmostEqual(hdr["taxable_amount"], 40.0, places=2)
        self.assertAlmostEqual(hdr["cgst_amount"], 0.0, places=2)
        self.assertAlmostEqual(hdr["sgst_amount"], 0.0, places=2)
        self.assertAlmostEqual(hdr["igst_amount"], 0.0, places=2)
        self.assertAlmostEqual(hdr["total_gst_amount"], 0.0, places=2)
        for it in items:
            self.assertAlmostEqual(it["gst_percent"], 0.0, places=2)
            self.assertAlmostEqual(it["cgst_amount"], 0.0, places=2)
            self.assertAlmostEqual(it["sgst_amount"], 0.0, places=2)
            self.assertAlmostEqual(it["igst_amount"], 0.0, places=2)
            self.assertAlmostEqual(it["taxable_amount"], it["amount"], places=2)

        # Counter Sale UI check: blank tax item in Composition shows banner & NO empty-tax warning
        _get_qapp()
        from screens.counter_sale import _SalePanel

        panel = _SalePanel(invoice=hdr)
        try:
            self.assertEqual(
                panel._gst_summary_label.text(),
                "Composition Mode — Bill of Supply (No GST)",
            )
            self.assertEqual(panel._tax_warning_label.text(), "")
            self.assertFalse(panel._tax_warning_label.isVisible())
        finally:
            panel.close()
            panel.deleteLater()
            QApplication.processEvents()

        # Ledger checks: NO Output GST credited; full amount credited to SALES; TB balanced
        roles = _ledger_totals_for_ref(SOURCE_COUNTER_SALE, sale_id)
        self.assertEqual(roles.get(ROLE_OUTPUT_CGST, (0.0, 0.0)), (0.0, 0.0))
        self.assertEqual(roles.get(ROLE_OUTPUT_SGST, (0.0, 0.0)), (0.0, 0.0))
        self.assertEqual(roles.get(ROLE_OUTPUT_IGST, (0.0, 0.0)), (0.0, 0.0))
        self.assertEqual(roles[ROLE_SALES], (0.0, 40.0))
        self.assertEqual(roles[ROLE_CASH], (40.0, 0.0))
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # Print checks across all 4 modules
        preview_txt = preview_pharmacy_a6_bill(sale_id)
        self.assertIn("Bill of Supply", preview_txt)
        self.assertIn("Composition Taxable Person", preview_txt)
        self.assertNotIn("Sales Bill", preview_txt)
        self.assertNotIn("Tax Invoice", preview_txt)
        self.assertNotIn("Taxable:", preview_txt)
        self.assertNotIn("CGST", preview_txt)
        self.assertNotIn("SGST", preview_txt)

        a6_pdf_path = os.path.join(self._tmp_dir, "comp_a6_receipt.pdf")
        generate_pharmacy_a6_bill(sale_id, a6_pdf_path)
        with open(a6_pdf_path, "rb") as fh:
            pdf_bytes = fh.read()
        self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"))
        pdf_text = pdf_bytes.decode("latin-1")
        self.assertIn("Bill of Supply", pdf_text)
        self.assertIn("Composition Taxable Person", pdf_text)
        self.assertNotIn("Taxable:", pdf_text)
        self.assertNotIn("CGST:", pdf_text)

        # Layout bounds check: every block fits within PHARMACY_A6 usable page height
        blocks = build_layout(hdr, items)
        max_y = max((run.y_mm for blk in blocks for run in blk.runs), default=0.0)
        self.assertLessEqual(max_y, PHARMACY_A6.height_mm - PHARMACY_A6.margin_bottom_mm + 1.0)

        # Counter sale A6 landscape & Cash Memo painter checks
        pages = paginate_counter_sale_bill(sale_id)
        self.assertEqual(pages[0]["head"].get("is_composition"), 1)
        drawn_texts: list[str] = []
        orig_draw_text = QPainter.drawText

        def _spy_draw_text(painter_self, *args, **kwargs):
            for a in args:
                if isinstance(a, str):
                    drawn_texts.append(a)
            return orig_draw_text(painter_self, *args, **kwargs)

        orig_draw_text_patch = QPainter.drawText
        try:
            QPainter.drawText = _spy_draw_text
            px = render_a6_cash_memo_pixmap(pages[0], dpi=150.0)
            self.assertGreater(px.width(), 0)
            self.assertGreater(px.height(), 0)
        finally:
            QPainter.drawText = orig_draw_text_patch

        joined_memo = "\n".join(drawn_texts)
        self.assertIn("Bill of Supply", joined_memo)
        self.assertIn("Composition Taxable Person", joined_memo)
        self.assertNotIn("Taxable:", joined_memo)
        self.assertNotIn("CGST", joined_memo)

        memo_pdf = os.path.join(self._tmp_dir, "comp_cash_memo.pdf")
        generate_counter_sale_pdf(sale_id, memo_pdf)
        self.assertTrue(os.path.exists(memo_pdf))
        with open(memo_pdf, "rb") as fh:
            self.assertTrue(fh.read(5).startswith(b"%PDF-"))

        # Direct print helper also picks "Bill of Supply" title cleanly
        captured_titles: list[str] = []
        import database.counter_sale_a6_bill as cs_a6

        orig_print = cs_a6.memo_a6.print_a6_cash_memo
        try:
            cs_a6.memo_a6.print_a6_cash_memo = lambda **kw: (captured_titles.append(kw.get("title", "")) or True)
            self.assertTrue(print_counter_sale_bill(sale_id, show_dialog=False))
        finally:
            cs_a6.memo_a6.print_a6_cash_memo = orig_print
        self.assertEqual(captured_titles, ["Bill of Supply"])

        # document_printing respects saved composition flag
        doc_txt = preview_document("Sales Bill", hdr, items)
        self.assertIn("Bill of Supply", doc_txt)
        self.assertIn("Composition Taxable Person", doc_txt)
        self.assertNotIn("CGST", doc_txt)

        # Saved bill flag preserved even AFTER switching mode back to REGULAR
        SettingsDAO.set_gst_mode(GST_MODE_REGULAR, user_name="comp_admin")
        after_switch_txt = preview_pharmacy_a6_bill(sale_id)
        self.assertIn("Bill of Supply", after_switch_txt)
        self.assertIn("Composition Taxable Person", after_switch_txt)
        self.assertNotIn("Taxable:", after_switch_txt)


class TestCompositionPurchaseAndGSTReport(_CompositionBaseTest):
    def test_01_composition_purchase_net_rate_no_itc_and_balanced_tb(self) -> None:
        data = self._seed_catalog()
        SettingsDAO.set_gst_mode(GST_MODE_COMPOSITION, user_name="comp_admin")

        # Purchase 10 @ 100.00 + 12% GST (120.00 GST, 1120.00 Net).
        # Caller passes net_rate=100.00 (ex-GST); Composition mode must include GST -> 112.00!
        pur_id = PurchaseDAO.insert_invoice(
            voucher_no="2026-2027-0002",
            voucher_date="2026-06-10",
            voucher_time="14:00:00",
            purchase_type="Credit",
            supplier_id=data["sup_id"],
            invoice_no="SUP-COMP-101",
            invoice_date="2026-06-10",
            invoice_net_amount=1120.0,
            bill_discount=0.0,
            due_date="",
            total_amount=1000.0,
            gst_amount=120.0,
            taxable_amount=1000.0,
            cgst_amount=60.0,
            sgst_amount=60.0,
            igst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=1120.0,
            remarks="Composition purchase no ITC",
            items=[
                {
                    "item_id": data["high_tax_id"],
                    "pack_size": "1",
                    "pay_qty": 10.0,
                    "free_qty": 0.0,
                    "batch_no": "VIT-COMP-1",
                    "expiry": "2028-06",
                    "rate": 100.0,
                    "mrp": 140.0,
                    "discount": 0.0,
                    "gst_percent": 12.0,
                    "taxable_amount": 1000.0,
                    "cgst_amount": 60.0,
                    "sgst_amount": 60.0,
                    "igst_amount": 0.0,
                    "gst_amount": 120.0,
                    "amount": 1000.0,
                    "purchase_rate": 100.0,
                    "net_rate": 100.0,
                    "pp": 100.0,
                }
            ],
        )

        p_hdr = PurchaseDAO.get_by_id(pur_id)
        p_items = PurchaseDAO.get_invoice_items(pur_id)
        self.assertEqual(p_hdr["is_composition"], 1)
        self.assertAlmostEqual(p_hdr["gst_amount"], 120.0, places=2)
        self.assertAlmostEqual(p_items[0]["net_rate"], 112.0, places=2)

        batches = StockDAO.get_stock_batches_for_item(data["high_tax_id"])
        self.assertEqual(len(batches), 1)
        self.assertAlmostEqual(batches[0]["net_rate"], 112.0, places=2)

        # Accounting: full 1120.00 debited to PURCHASE; 0.00 debited to Input CGST/SGST/IGST
        roles = _ledger_totals_for_ref(SOURCE_PURCHASE_INVOICE, pur_id)
        self.assertEqual(roles[ROLE_PURCHASE], (1120.0, 0.0))
        self.assertEqual(roles.get(ROLE_INPUT_CGST, (0.0, 0.0)), (0.0, 0.0))
        self.assertEqual(roles.get(ROLE_INPUT_SGST, (0.0, 0.0)), (0.0, 0.0))
        self.assertEqual(roles.get(ROLE_INPUT_IGST, (0.0, 0.0)), (0.0, 0.0))
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # GST Report over 2026-06-10..2026-06-10: 0 ITC claimed
        report = GSTReportDAO.get_full_gst_report(
            from_date="2026-06-10",
            to_date="2026-06-10",
        )
        self.assertEqual(len(report["purchase"]["rows"]), 1)
        self.assertFalse(report["purchase"]["rows"][0]["itc_eligible"])
        self.assertAlmostEqual(report["purchase"]["summary"]["eligible_gst"], 0.0, places=2)
        self.assertAlmostEqual(report["purchase"]["summary"]["composition_gst_amount"], 120.0, places=2)
        self.assertAlmostEqual(report["net_payable"]["gross_input"]["total_gst"], 0.0, places=2)
        self.assertAlmostEqual(report["net_payable"]["net_input"]["total_gst"], 0.0, places=2)
        self.assertAlmostEqual(report["net_payable"]["total"], 0.0, places=2)

        # UI check on Purchase Invoice & GST Report pages
        _get_qapp()
        from screens.gst_report import GSTReportPage
        from screens.purchase_invoice import _InvoiceDialog

        pur_dlg = _InvoiceDialog()
        gst_page = GSTReportPage()
        try:
            self.assertIn("Composition Mode — GST included in Cost (No ITC)", pur_dlg.gst_split_label.text())
            gst_page._render(report)
            self.assertIn("[COMPOSITION]", gst_page._shop_gstin_lbl.text())
            self.assertIn("Eligible ITC: 0.00", gst_page._pur_subtotal_lbl.text())
            self.assertEqual(gst_page._net_labels["input"].text(), "Net Input: 0.00")
        finally:
            pur_dlg.close()
            pur_dlg.deleteLater()
            gst_page.close()
            gst_page.deleteLater()
            QApplication.processEvents()


class TestRegularModeUnchanged(_CompositionBaseTest):
    def test_01_switch_back_to_regular_dolo_5_pct_sale_and_purchase_itc_untouched(self) -> None:
        data = self._seed_catalog()
        SettingsDAO.set_gst_mode(GST_MODE_COMPOSITION, user_name="comp_admin")
        SettingsDAO.set_gst_mode(GST_MODE_REGULAR, user_name="comp_admin")
        self.assertFalse(SettingsDAO.is_composition_mode())

        dolo_batch = StockDAO.get_stock_batches_for_item(data["dolo_id"])[0]
        # Dolo 5% sale: qty 5 of pack 10 @ MRP 30 -> Rs 15.00 = 14.29 + 0.36 + 0.35
        reg_sale_id = SalesDAO.insert_invoice(
            bill_no="CS-REG-001",
            sale_date="2026-06-15",
            sale_time="12:00:00",
            sale_type="Cash",
            customer_id=data["cust_id"],
            patient_name="Ramesh Kulkarni",
            doctor_id=None,
            discount=0.0,
            paid_amount=15.0,
            total_amount=15.0,
            round_off=0.0,
            net_amount=15.0,
            remarks="Regular Dolo 5%",
            items=[
                {
                    "item_id": data["dolo_id"],
                    "stock_batch_id": dolo_batch["id"],
                    "pack_size": "10",
                    "batch_no": dolo_batch["batch_no"],
                    "expiry": dolo_batch["expiry"],
                    "mrp": 30.0,
                    "sale_qty": 5.0,
                    "discount_amount": 0.0,
                    "amount": 15.0,
                }
            ],
        )

        s_hdr = SalesDAO.get_by_id(reg_sale_id)
        self.assertEqual(s_hdr["is_composition"], 0)
        self.assertAlmostEqual(s_hdr["taxable_amount"], 14.29, places=2)
        self.assertAlmostEqual(s_hdr["cgst_amount"], 0.36, places=2)
        self.assertAlmostEqual(s_hdr["sgst_amount"], 0.35, places=2)
        self.assertAlmostEqual(s_hdr["total_gst_amount"], 0.71, places=2)

        reg_preview = preview_pharmacy_a6_bill(reg_sale_id)
        self.assertIn("Sales Bill", reg_preview)
        self.assertNotIn("Bill of Supply", reg_preview)
        self.assertIn("14.29", reg_preview)

        # Regular Purchase: 10 @ 100.00 + 12% GST (120.00) -> NetRate stays 100.00, Input CGST/SGST debited
        reg_pur_id = PurchaseDAO.insert_invoice(
            voucher_no="2026-2027-0003",
            voucher_date="2026-06-15",
            voucher_time="12:30:00",
            purchase_type="Credit",
            supplier_id=data["sup_id"],
            invoice_no="SUP-REG-202",
            invoice_date="2026-06-15",
            invoice_net_amount=1120.0,
            bill_discount=0.0,
            due_date="",
            total_amount=1000.0,
            gst_amount=120.0,
            taxable_amount=1000.0,
            cgst_amount=60.0,
            sgst_amount=60.0,
            igst_amount=0.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=1120.0,
            remarks="Regular purchase with ITC",
            items=[
                {
                    "item_id": data["high_tax_id"],
                    "pack_size": "1",
                    "pay_qty": 10.0,
                    "free_qty": 0.0,
                    "batch_no": "VIT-REG-1",
                    "expiry": "2028-06",
                    "rate": 100.0,
                    "mrp": 140.0,
                    "discount": 0.0,
                    "gst_percent": 12.0,
                    "taxable_amount": 1000.0,
                    "cgst_amount": 60.0,
                    "sgst_amount": 60.0,
                    "igst_amount": 0.0,
                    "gst_amount": 120.0,
                    "amount": 1000.0,
                    "purchase_rate": 100.0,
                    "net_rate": 100.0,
                    "pp": 100.0,
                }
            ],
        )

        p_hdr = PurchaseDAO.get_by_id(reg_pur_id)
        p_items = PurchaseDAO.get_invoice_items(reg_pur_id)
        self.assertEqual(p_hdr["is_composition"], 0)
        self.assertAlmostEqual(p_items[0]["net_rate"], 100.0, places=2)

        p_roles = _ledger_totals_for_ref(SOURCE_PURCHASE_INVOICE, reg_pur_id)
        self.assertEqual(p_roles[ROLE_PURCHASE], (1000.0, 0.0))
        self.assertEqual(p_roles[ROLE_INPUT_CGST], (60.0, 0.0))
        self.assertEqual(p_roles[ROLE_INPUT_SGST], (60.0, 0.0))
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        report = GSTReportDAO.get_full_gst_report(
            from_date="2026-06-15",
            to_date="2026-06-15",
        )
        self.assertAlmostEqual(report["net_payable"]["net_input"]["total_gst"], 120.0, places=2)
        self.assertAlmostEqual(report["net_payable"]["net_output"]["total_gst"], 0.71, places=2)
        self.assertAlmostEqual(report["net_payable"]["total"], -119.29, places=2)


if __name__ == "__main__":
    unittest.main()
