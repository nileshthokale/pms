"""Tests for Purchase GST Breakup, Supplier GSTIN, Free Qty GST Setting, and Migration."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication(sys.argv)

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.settings_dao import SettingsDAO
from database.supplier_dao import SupplierDAO
from database.trial_balance_dao import TrialBalanceDAO
from database.unit_dao import UnitDAO
from screens.purchase_invoice import _InvoiceDialog
from screens.shop_settings import ShopSettingsDialog, ShopSettingsPage
from screens.supplier_master import _SupplierDialog
from tools.migrate_purchase_gst_split import migrate_purchase_splits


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


class TestPurchaseGSTBreakup(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("test_purchase_gst_")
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

        self.company_id = CompanyDAO.insert("Test Pharma", "TP")
        self.unit_id = UnitDAO.insert("Strip")
        self.item_12 = ItemDAO.insert(
            item_name="AUGMENTIN 625",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="12",
            rate=100.0,
            mrp=160.0,
        )
        self.item_5 = ItemDAO.insert(
            item_name="DOLO 650",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="15",
            tax_structure="5",
            rate=10.50,
            mrp=30.0,
        )
        self.sup_mh = SupplierDAO.insert(
            "MH SUPPLIER",
            state="MAHARASHTRA",
            gstin="27ABCDE1234F1Z5",
        )
        self.sup_gj = SupplierDAO.insert(
            "GJ SUPPLIER",
            state="GUJARAT",
            gstin="24ABCDE1234F1Z5",
        )
        self.sup_gstin_override = SupplierDAO.insert(
            "DL SUPPLIER",
            state="MAHARASHTRA",
            gstin="07ABCDE1234F1Z5",
        )

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    def test_01_intra_and_inter_state_purchase_gst_split_dao(self):
        # 1. Intra-state 12% purchase: 10 * 100 = 1000, GST = 120 -> CGST 60, SGST 60
        pid_intra = PurchaseDAO.insert_invoice(
            voucher_no="PV-INTRA-1",
            voucher_date="2026-04-10",
            voucher_time="10:00",
            purchase_type="Credit",
            supplier_id=self.sup_mh,
            invoice_no="INV-MH-1",
            invoice_date="2026-04-10",
            invoice_net_amount=1120.0,
            bill_discount=0.0,
            due_date="2026-05-10",
            total_amount=1000.0,
            gst_amount=120.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=1120.0,
            remarks="",
            items=[{
                "item_id": self.item_12,
                "pack_size": "10",
                "pay_qty": 10.0,
                "free_qty": 0.0,
                "batch_no": "B-MH-1",
                "expiry": "2028-12-31",
                "rate": 100.0,
                "mrp": 160.0,
                "discount": 0.0,
                "gst_percent": 12.0,
                "gst_amount": 120.0,
                "amount": 1000.0,
                "purchase_rate": 112.0,
                "net_rate": 112.0,
                "pp": 25.0,
            }],
        )
        inv1 = PurchaseDAO.get_by_id(pid_intra)
        self.assertEqual(inv1["taxable_amount"], 1000.0)
        self.assertEqual(inv1["cgst_amount"], 60.0)
        self.assertEqual(inv1["sgst_amount"], 60.0)
        self.assertEqual(inv1["igst_amount"], 0.0)
        it1 = PurchaseDAO.get_invoice_items(pid_intra)[0]
        self.assertEqual(it1["cgst_amount"], 60.0)
        self.assertEqual(it1["sgst_amount"], 60.0)
        self.assertEqual(it1["igst_amount"], 0.0)

        # 2. Odd paisa intra-state: 1 * 10.50 @ 5% = 0.53 GST -> CGST 0.27, SGST 0.26
        pid_paisa = PurchaseDAO.insert_invoice(
            voucher_no="PV-INTRA-2",
            voucher_date="2026-04-10",
            voucher_time="10:05",
            purchase_type="Cash",
            supplier_id=self.sup_mh,
            invoice_no="INV-MH-2",
            invoice_date="2026-04-10",
            invoice_net_amount=11.0,
            bill_discount=0.0,
            due_date="2026-04-10",
            total_amount=10.50,
            gst_amount=0.53,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=11.0,
            round_off=-0.03,
            net_amount=11.0,
            remarks="",
            items=[{
                "item_id": self.item_5,
                "pack_size": "15",
                "pay_qty": 1.0,
                "free_qty": 0.0,
                "batch_no": "B-ODD",
                "expiry": "2028-12-31",
                "rate": 10.50,
                "mrp": 30.0,
                "discount": 0.0,
                "gst_percent": 5.0,
                "gst_amount": 0.53,
                "amount": 10.50,
                "purchase_rate": 11.03,
                "net_rate": 11.03,
                "pp": 25.0,
            }],
        )
        inv_odd = PurchaseDAO.get_by_id(pid_paisa)
        self.assertEqual(inv_odd["cgst_amount"], 0.27)
        self.assertEqual(inv_odd["sgst_amount"], 0.26)
        self.assertEqual(round(inv_odd["cgst_amount"] + inv_odd["sgst_amount"], 2), 0.53)

        # 3. Inter-state supplier (GJ state 24 + GSTIN 07 override test) -> IGST only
        for sup_id, inv_no in ((self.sup_gj, "INV-GJ-1"), (self.sup_gstin_override, "INV-DL-1")):
            pid_inter = PurchaseDAO.insert_invoice(
                voucher_no=f"PV-{inv_no}",
                voucher_date="2026-04-11",
                voucher_time="11:00",
                purchase_type="Credit",
                supplier_id=sup_id,
                invoice_no=inv_no,
                invoice_date="2026-04-11",
                invoice_net_amount=1120.0,
                bill_discount=0.0,
                due_date="2026-05-11",
                total_amount=1000.0,
                gst_amount=120.0,
                debit_note_amount=0.0,
                other_amount=0.0,
                paid_amount=0.0,
                round_off=0.0,
                net_amount=1120.0,
                remarks="",
                items=[{
                    "item_id": self.item_12,
                    "pack_size": "10",
                    "pay_qty": 10.0,
                    "free_qty": 0.0,
                    "batch_no": f"B-{inv_no}",
                    "expiry": "2028-12-31",
                    "rate": 100.0,
                    "mrp": 160.0,
                    "discount": 0.0,
                    "gst_percent": 12.0,
                    "gst_amount": 120.0,
                    "amount": 1000.0,
                    "purchase_rate": 112.0,
                    "net_rate": 112.0,
                    "pp": 25.0,
                }],
            )
            inv_inter = PurchaseDAO.get_by_id(pid_inter)
            self.assertEqual(inv_inter["cgst_amount"], 0.0)
            self.assertEqual(inv_inter["sgst_amount"], 0.0)
            self.assertEqual(inv_inter["igst_amount"], 120.0)

        tb = TrialBalanceDAO.get_trial_balance("2026-04-30")
        self.assertTrue(tb["totals"]["balanced"])

    def test_02_ui_gst_on_free_qty_toggle_and_supplier_switch_recalc(self):
        dlg = _InvoiceDialog()
        try:
            # Select intra-state MH supplier
            dlg.supplier_combo.setCurrentIndex(dlg.supplier_combo.findData(self.sup_mh))
            dlg.invoice_no_edit.setText("UI-1")

            # Add item: Pay 10, Free 2, Rate 100, GST 12%
            idx = dlg._entry_bar.item_combo.findData(self.item_12)
            dlg._entry_bar.item_combo.setCurrentIndex(idx)
            dlg._entry_bar.pay_qty_edit.setText("10")
            dlg._entry_bar.free_qty_edit.setText("2")
            dlg._entry_bar.batch_edit.setText("UI-B1")
            dlg._entry_bar.expiry_edit.setText("31-12-2029")
            dlg._entry_bar.rate_edit.setText("100.00")
            dlg._entry_bar.mrp_edit.setText("160.00")
            dlg._on_add_item()

            # Default: GST on free qty is No -> amount=1000, taxable=1000, gst=120, CGST=60, SGST=60
            self.assertFalse(dlg.gst_free_qty_btn.isChecked())
            r = dlg._item_rows[0]
            self.assertEqual(r.amount, 1000.0)
            self.assertEqual(r.taxable_amount, 1000.0)
            self.assertEqual(r.gst_amount, 120.0)
            self.assertEqual(r.cgst_amount, 60.0)
            self.assertEqual(r.sgst_amount, 60.0)
            self.assertEqual(r.igst_amount, 0.0)
            self.assertIn("CGST: 60.00", dlg.gst_split_label.text())

            # Toggle GST on free qty ON -> amount stays 1000, taxable becomes 1200, GST = 144 (72+72)
            dlg.gst_free_qty_btn.click()
            app.processEvents()
            self.assertTrue(SettingsDAO.is_gst_on_free_qty())
            self.assertEqual(r.amount, 1000.0)
            self.assertEqual(r.taxable_amount, 1200.0)
            self.assertEqual(r.gst_amount, 144.0)
            self.assertEqual(r.cgst_amount, 72.0)
            self.assertEqual(r.sgst_amount, 72.0)
            self.assertEqual(dlg.gst_label.text(), "144.00")
            self.assertEqual(dlg.net_amt_label.text(), "1144.00")

            # Switch to inter-state supplier GJ -> flips CGST/SGST to IGST 144.00
            dlg.supplier_combo.setCurrentIndex(dlg.supplier_combo.findData(self.sup_gj))
            app.processEvents()
            self.assertEqual(r.cgst_amount, 0.0)
            self.assertEqual(r.sgst_amount, 0.0)
            self.assertEqual(r.igst_amount, 144.0)
            self.assertIn("IGST: 144.00", dlg.gst_split_label.text())

            # Save invoice via UI
            dlg._on_save()
            self.assertTrue(dlg.was_saved)
        finally:
            dlg.close()

        invs = PurchaseDAO.get_all_filtered(supplier_id=self.sup_gj)
        self.assertEqual(len(invs), 1)
        inv = invs[0]
        self.assertEqual(inv["taxable_amount"], 1200.0)
        self.assertEqual(inv["igst_amount"], 144.0)
        self.assertEqual(inv["cgst_amount"], 0.0)
        self.assertEqual(inv["sgst_amount"], 0.0)

    def test_03_supplier_edit_dialog_by_id_and_gstin_save(self):
        dlg = _SupplierDialog(supplier_id=self.sup_mh)
        try:
            self.assertEqual(dlg._gstin_edit.text(), "27ABCDE1234F1Z5")
            # Change to Karnataka GSTIN and blank state -> auto-fills KARNATAKA
            dlg._state_edit.clear()
            dlg._gstin_edit.setText("29abcde1234f1z5")
            self.assertEqual(dlg._state_edit.text(), "KARNATAKA")
            dlg._on_save()
            self.assertTrue(dlg.was_saved)
        finally:
            dlg.close()

        updated = SupplierDAO.get_by_id(self.sup_mh)
        self.assertEqual(updated["gstin"], "29ABCDE1234F1Z5")
        self.assertEqual(updated["state"], "KARNATAKA")
        self.assertEqual(updated["ledger_tax_no"], "29ABCDE1234F1Z5")

    def test_04_shop_settings_page_and_dialog_persistence(self):
        page = ShopSettingsPage()
        try:
            page.shop_name_edit.setText("MY MEDICAL STORE")
            page.shop_gstin_edit.setText("29AABCU9603R1ZM")
            page.gst_on_free_qty_combo.setCurrentIndex(
                page.gst_on_free_qty_combo.findData(True)
            )
            self.assertTrue(page._on_save())
        finally:
            page.close()

        prof = SettingsDAO.get_shop_profile()
        self.assertEqual(prof["shop_name"], "MY MEDICAL STORE")
        self.assertEqual(prof["shop_gstin"], "29AABCU9603R1ZM")
        self.assertEqual(prof["shop_state_code"], "29")
        self.assertEqual(prof["shop_state"], "KARNATAKA")
        self.assertTrue(SettingsDAO.is_gst_on_free_qty())

        dlg = ShopSettingsDialog()
        dlg.close()

    def test_05_legacy_unsplit_purchase_and_explicit_migration_cli(self):
        # Insert a purchase simulating pre-upgrade NULL split
        pid = PurchaseDAO.insert_invoice(
            voucher_no="PV-LEG-1",
            voucher_date="2025-12-01",
            voucher_time="09:00",
            purchase_type="Credit",
            supplier_id=self.sup_mh,
            invoice_no="LEG-1",
            invoice_date="2025-12-01",
            invoice_net_amount=525.0,
            bill_discount=0.0,
            due_date="2025-12-31",
            total_amount=500.0,
            gst_amount=25.0,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=525.0,
            remarks="",
            items=[{
                "item_id": self.item_5,
                "pack_size": "15",
                "pay_qty": 10.0,
                "free_qty": 0.0,
                "batch_no": "B-LEG",
                "expiry": "2028-12-31",
                "rate": 50.0,
                "mrp": 70.0,
                "discount": 0.0,
                "gst_percent": 5.0,
                "gst_amount": 25.0,
                "amount": 500.0,
                "purchase_rate": 52.5,
                "net_rate": 52.5,
                "pp": 25.0,
            }],
            record_gst_split=False,
        )
        inv = PurchaseDAO.get_by_id(pid)
        self.assertIsNone(inv["cgst_amount"])
        self.assertIsNone(inv["taxable_amount"])

        # Dry run touches nothing
        dry = migrate_purchase_splits(self.db_path, apply=False)
        self.assertEqual(dry, {"invoices_touched": 1, "items_touched": 1})
        self.assertIsNone(PurchaseDAO.get_by_id(pid)["cgst_amount"])

        # Apply updates exact rows with 50/50 split (25.00 -> 12.50 + 12.50)
        res = migrate_purchase_splits(self.db_path, apply=True)
        self.assertEqual(res, {"invoices_touched": 1, "items_touched": 1})
        inv_after = PurchaseDAO.get_by_id(pid)
        self.assertEqual(inv_after["taxable_amount"], 500.0)
        self.assertEqual(inv_after["cgst_amount"], 12.5)
        self.assertEqual(inv_after["sgst_amount"], 12.5)
        self.assertEqual(inv_after["igst_amount"], 0.0)

        # Idempotent second run
        res2 = migrate_purchase_splits(self.db_path, apply=True)
        self.assertEqual(res2, {"invoices_touched": 0, "items_touched": 0})


if __name__ == "__main__":
    unittest.main(verbosity=2)
