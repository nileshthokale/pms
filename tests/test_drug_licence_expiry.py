"""Tests for Item 9: Drug Licence Expiry (Shop Settings + 90/30/7 Alerts + Mobile Alerts, No Billing Block)."""

from __future__ import annotations

from datetime import date, timedelta
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication, QMessageBox

app = QApplication.instance() or QApplication([])

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.item_dao import ItemDAO
from database.owner_sync_dao import build_owner_snapshot
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.settings_dao import (
    SettingsDAO,
    classify_drug_licence_expiry,
    evaluate_drug_licence_alerts,
    summarize_drug_licence_alerts,
)
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO
from license_server.owner_routes import _resolve_snapshot_alerts
from screens.counter_sale import CounterSalePage, SalesBillReviewDialog
from screens.purchase_invoice import _InvoiceDialog
from screens.shop_settings import ShopSettingsDialog, ShopSettingsPage
from ui.main_window import PharmacyMainWindow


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


class TestDrugLicenceExpiry(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("test_dl_expiry_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        self.prev_prot = os.environ.get("PHARMACY_TEST_PROTECTED_DB")
        self.prev_safe = os.environ.get("PHARMACY_TEST_SAFE_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        os.environ["PHARMACY_TEST_PROTECTED_DB"] = str(Path("data/pharmacy.db").resolve())
        os.environ["PHARMACY_TEST_SAFE_DB"] = self.db_path

        init_database()
        ensure_system_ledgers()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        auth.session.login("admin", "admin-pass-1")

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        if self.prev_prot is None:
            os.environ.pop("PHARMACY_TEST_PROTECTED_DB", None)
        else:
            os.environ["PHARMACY_TEST_PROTECTED_DB"] = self.prev_prot
        if self.prev_safe is None:
            os.environ.pop("PHARMACY_TEST_SAFE_DB", None)
        else:
            os.environ["PHARMACY_TEST_SAFE_DB"] = self.prev_safe
        _cleanup_db(self.db_path)

    def test_01_fresh_db_defaults_blank_and_no_alerts(self):
        prof = SettingsDAO.get_shop_profile()
        self.assertEqual(prof["dl_20_expiry"], "")
        self.assertEqual(prof["dl_21_expiry"], "")
        self.assertEqual(prof["dl_20c_expiry"], "")
        self.assertEqual(SettingsDAO.get_drug_licence_alerts(), [])

        page = ShopSettingsPage()
        try:
            self.assertEqual(page.dl_20_expiry_edit.text(), "")
            self.assertEqual(page.dl_21_expiry_edit.text(), "")
            self.assertEqual(page.dl_20c_expiry_edit.text(), "")
            self.assertEqual(page._dl_20_badge.text(), "Unset")
        finally:
            page.close()
            page.deleteLater()
            app.processEvents()

    def test_02_threshold_classification_91_90_30_7_0_neg1_and_invalid_blank(self):
        ref = date(2026, 12, 29)

        # >90 days (91d): OK, no active alert
        ok_91 = classify_drug_licence_expiry("2027-03-30", reference_date=ref, key="dl_20_expiry", form="Form 20")
        self.assertIsNotNone(ok_91)
        self.assertEqual(ok_91["days_left"], 91)
        self.assertEqual(ok_91["bucket"], "ok")
        self.assertEqual(ok_91["severity"], "OK")
        self.assertFalse(ok_91["is_alert"])
        self.assertFalse(ok_91["is_expired"])

        # 90d boundary: NOTICE
        n_90 = classify_drug_licence_expiry("2027-03-29", reference_date=ref, key="dl_20_expiry", form="Form 20")
        self.assertEqual(n_90["days_left"], 90)
        self.assertEqual(n_90["bucket"], "90d")
        self.assertEqual(n_90["severity"], "NOTICE")
        self.assertTrue(n_90["is_alert"])

        # 31d boundary: still 90d NOTICE
        n_31 = classify_drug_licence_expiry("2027-01-29", reference_date=ref, key="dl_20_expiry", form="Form 20")
        self.assertEqual(n_31["days_left"], 31)
        self.assertEqual(n_31["bucket"], "90d")

        # 30d boundary: WARNING
        w_30 = classify_drug_licence_expiry("2027-01-28", reference_date=ref, key="dl_20_expiry", form="Form 20")
        self.assertEqual(w_30["days_left"], 30)
        self.assertEqual(w_30["bucket"], "30d")
        self.assertEqual(w_30["severity"], "WARNING")
        self.assertTrue(w_30["is_alert"])

        # 8d boundary: still 30d WARNING
        w_8 = classify_drug_licence_expiry("2027-01-06", reference_date=ref, key="dl_20_expiry", form="Form 20")
        self.assertEqual(w_8["days_left"], 8)
        self.assertEqual(w_8["bucket"], "30d")

        # 7d boundary: URGENT (accepts DD-MM-YYYY too)
        u_7 = classify_drug_licence_expiry("05-01-2027", reference_date=ref, key="dl_21_expiry", form="Form 21")
        self.assertEqual(u_7["days_left"], 7)
        self.assertEqual(u_7["expiry_iso"], "2027-01-05")
        self.assertEqual(u_7["bucket"], "7d")
        self.assertEqual(u_7["severity"], "URGENT")
        self.assertTrue(u_7["is_alert"])
        self.assertFalse(u_7["is_expired"])

        # 0d boundary (expires today): CRITICAL expired
        e_0 = classify_drug_licence_expiry("2026-12-29", reference_date=ref, key="dl_20_expiry", form="Form 20")
        self.assertEqual(e_0["days_left"], 0)
        self.assertEqual(e_0["bucket"], "expired")
        self.assertEqual(e_0["severity"], "CRITICAL")
        self.assertTrue(e_0["is_alert"])
        self.assertTrue(e_0["is_expired"])

        # -1d (already expired): CRITICAL expired
        e_neg1 = classify_drug_licence_expiry("2026-12-28", reference_date=ref, key="dl_20c_expiry", form="Form 20C")
        self.assertEqual(e_neg1["days_left"], -1)
        self.assertEqual(e_neg1["bucket"], "expired")
        self.assertEqual(e_neg1["severity"], "CRITICAL")
        self.assertTrue(e_neg1["is_expired"])

        # Blank and invalid dates safely ignored (never raise)
        for bad in ("", "   ", None, "not-a-date", "2026-02-30", "99/99/9999", "DD-MM-YYYY"):
            self.assertIsNone(classify_drug_licence_expiry(bad, reference_date=ref))

        alerts = evaluate_drug_licence_alerts(
            {
                "shop_licence": "20-MH-AHM-61069,21-MH-AHM-61070,20C-MH-AHM-61071",
                "dl_20_expiry": "2027-03-30",  # 91d -> ignored
                "dl_21_expiry": "05-01-2027",  # 7d -> URGENT
                "dl_20c_expiry": "invalid-dt",  # invalid -> ignored
            },
            reference_date=ref,
        )
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["form"], "Form 21")
        self.assertEqual(alerts[0]["licence_no"], "21-MH-AHM-61070")
        self.assertEqual(summarize_drug_licence_alerts(alerts), {
            "total": 1,
            "expired": 0,
            "expiring_7": 1,
            "expiring_30": 0,
            "expiring_90": 0,
        })

    def test_03_shop_settings_persists_and_refreshes_main_window_banner_live(self):
        today = date.today()
        in_5d = (today + timedelta(days=5)).isoformat()
        in_25d = (today + timedelta(days=25)).isoformat()
        in_120d = (today + timedelta(days=120)).isoformat()

        win = PharmacyMainWindow(initialize_database=False)
        try:
            win.resize(1366, 768)
            win.show()
            app.processEvents()

            # Fresh DB -> banner hidden
            self.assertFalse(win._dl_banner.isVisible())

            # Save DL expiry via ShopSettingsDialog -> MainWindow listener fires live!
            dlg = ShopSettingsDialog(win)
            try:
                dlg.page.shop_name_edit.setText("SHREE BALAJI MEDICAL")
                dlg.page.shop_licence_edit.setText("20-MH-AHM-61069,21-MH-AHM-61070")
                dlg.page.dl_20_expiry_edit.setText(in_5d)
                dlg.page.dl_21_expiry_edit.setText(in_25d)
                dlg.page.dl_20c_expiry_edit.setText(in_120d)  # >90d -> no alert
                dlg._on_save_and_close()
                app.processEvents()
                self.assertTrue(dlg.was_saved)
            finally:
                dlg.close()

            prof = SettingsDAO.get_shop_profile()
            self.assertEqual(prof["dl_20_expiry"], in_5d)
            self.assertEqual(prof["dl_21_expiry"], in_25d)
            self.assertEqual(prof["dl_20c_expiry"], in_120d)

            # Banner appeared live without restarting MainWindow!
            self.assertTrue(win._dl_banner.isVisible())
            self.assertIn("DL URGENT", win._dl_banner.severity_badge.text())
            self.assertIn("Form 20", win._dl_banner.message_label.text())
            self.assertIn("Non-blocking", win._dl_banner.message_label.text())
            self.assertIn("Form 21", win._dl_banner.toolTip())
            self.assertNotIn("Form 20C", win._dl_banner.message_label.text())

            # Dismissible without affecting app operation
            win._dl_banner.dismiss_btn.click()
            app.processEvents()
            self.assertFalse(win._dl_banner.isVisible())

            # Saving an expired date re-displays the banner with EXPIRED badge
            SettingsDAO.save_shop_profile(dl_20_expiry=(today - timedelta(days=2)).isoformat())
            app.processEvents()
            self.assertTrue(win._dl_banner.isVisible())
            self.assertEqual(win._dl_banner.severity_badge.text(), "DL EXPIRED")

            # Clearing expiry dates hides the banner automatically
            SettingsDAO.save_shop_profile(dl_20_expiry="", dl_21_expiry="", dl_20c_expiry="")
            app.processEvents()
            self.assertFalse(win._dl_banner.isVisible())
        finally:
            win.close()
            win.deleteLater()
            app.processEvents()

    def test_04_mobile_alerts_snapshot_and_owner_routes_include_dl_expiry(self):
        SettingsDAO.save_shop_profile(
            shop_name="SHREE BALAJI MEDICAL",
            shop_licence="20-MH-AHM-61069,21-MH-AHM-61070,20C-MH-AHM-61071",
            dl_20_expiry="2026-12-25",   # -4d -> expired
            dl_21_expiry="2027-01-03",   # 5d  -> 7d URGENT
            dl_20c_expiry="2027-02-20",  # 53d -> 90d NOTICE
        )

        snap = build_owner_snapshot(db_path=self.db_path, today="2026-12-29")
        self.assertEqual(snap["shop"]["dl_20_expiry"], "2026-12-25")
        self.assertEqual(snap["shop"]["dl_21_expiry"], "2027-01-03")
        self.assertEqual(snap["shop"]["dl_20c_expiry"], "2027-02-20")
        self.assertEqual(snap["summary"]["drug_licence_alert_count"], 3)

        dl_alerts = snap["alerts"]["drug_licence_alerts"]
        self.assertEqual([a["bucket"] for a in dl_alerts], ["expired", "7d", "90d"])
        self.assertEqual([a["severity"] for a in dl_alerts], ["CRITICAL", "URGENT", "NOTICE"])
        self.assertEqual([a["licence_no"] for a in dl_alerts], [
            "20-MH-AHM-61069",
            "21-MH-AHM-61070",
            "20C-MH-AHM-61071",
        ])
        self.assertEqual(snap["alerts"]["drug_licence_counts"], {
            "total": 3,
            "expired": 1,
            "expiring_7": 1,
            "expiring_30": 0,
            "expiring_90": 1,
        })

        # Verify owner_routes._resolve_snapshot_alerts handles both new snapshots
        # and legacy snapshots where shop has dl_*_expiry without precomputed alerts
        resolved_new = _resolve_snapshot_alerts(snap)
        self.assertEqual(len(resolved_new["drug_licence_alerts"]), 3)

        legacy_payload = {
            "business_date": "2026-12-29",
            "shop": {
                "name": "Legacy Shop",
                "licence": "20-MH-AHM-61069",
                "dl_20_expiry": "2027-01-15",  # 17d -> 30d WARNING
            },
            "stock": [],
        }
        resolved_legacy = _resolve_snapshot_alerts(legacy_payload)
        self.assertEqual(resolved_legacy["drug_licence_counts"]["expiring_30"], 1)
        self.assertEqual(resolved_legacy["drug_licence_alerts"][0]["bucket"], "30d")

    def test_05_counter_sale_and_purchase_save_succeed_when_dl_expiring_or_expired_no_block(self):
        today = date.today()
        # Configure DL as already expired AND 5 days away (worst case)
        SettingsDAO.save_shop_profile(
            shop_name="EXPIRED DL MEDICAL",
            shop_state="MAHARASHTRA",
            shop_state_code="27",
            shop_licence="20-MH-AHM-61069,21-MH-AHM-61070",
            dl_20_expiry=(today - timedelta(days=10)).isoformat(),
            dl_21_expiry=(today + timedelta(days=5)).isoformat(),
        )

        comp_id = CompanyDAO.insert("ACME PHARMA", "AP")
        unit_id = UnitDAO.insert("TAB")
        item_id = ItemDAO.insert(
            "PARACETAMOL 500",
            unit_id=unit_id,
            company_id=comp_id,
            pack_size="10",
            tax_structure="5",
            rate=20.0,
            mrp=30.0,
        )
        sup_id = SupplierDAO.insert("APEX SUPPLIERS", state="MAHARASHTRA")
        cust_id = CustomerDAO.get_or_create_walkin()

        # 1. Purchase UI Save succeeds with expired DL (no billing block!)
        with (
            mock.patch.object(QMessageBox, "warning", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
        ):
            pdlg = _InvoiceDialog()
            try:
                pdlg.supplier_combo.setCurrentIndex(pdlg.supplier_combo.findData(sup_id))
                pdlg.invoice_no_edit.setText("INV-DL-1")
                pdlg._entry_bar.item_combo.setCurrentIndex(pdlg._entry_bar.item_combo.findData(item_id))
                pdlg._entry_bar.pack_edit.setText("10")
                pdlg._entry_bar.pay_qty_edit.setText("5")
                pdlg._entry_bar.free_qty_edit.setText("0")
                pdlg._entry_bar.batch_edit.setText("DL-TEST-B1")
                pdlg._entry_bar.expiry_edit.setText((today + timedelta(days=365)).strftime("%d-%m-%Y"))
                pdlg._entry_bar.rate_edit.setText("20")
                pdlg._entry_bar.mrp_edit.setText("30")
                pdlg._entry_bar.gst_edit.setText("5")
                pdlg._on_add_item()
                self.assertEqual(len(pdlg._item_rows), 1)
                pdlg._on_save()
                self.assertTrue(pdlg.was_saved, "Purchase Save must NOT be blocked by DL expiry")
            finally:
                pdlg.close()
                pdlg.deleteLater()
                app.processEvents()

        self.assertEqual(len(PurchaseDAO.get_all_filtered(supplier_id=sup_id)), 1)

        # 2. Counter Sale UI Save (via SalesBillReviewDialog) succeeds with expired DL (no billing block!)
        batches = StockDAO.get_stock_batches_for_item(item_id)
        self.assertEqual(len(batches), 1)

        with (
            mock.patch.object(QMessageBox, "warning", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "information", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
        ):
            cs_page = CounterSalePage()
            try:
                panel = cs_page._sale_panel
                panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(cust_id))
                panel.patient_name_edit.setText("RAMESH PATIL")
                panel._entry_bar.item_combo.setCurrentIndex(panel._entry_bar.item_combo.findData(item_id))
                app.processEvents()
                idx_b = panel._entry_bar.batch_combo.findData(batches[0]["id"])
                self.assertGreaterEqual(idx_b, 0)
                panel._entry_bar.batch_combo.setCurrentIndex(idx_b)
                panel._entry_bar._on_batch_changed(idx_b)
                panel._entry_bar.qty_edit.setText("10")
                panel._entry_bar.add_btn.click()
                self.assertEqual(len(panel._item_rows), 1)

                review_dlg = SalesBillReviewDialog(panel, cs_page)
                try:
                    review_dlg._on_final_save()
                    self.assertTrue(
                        review_dlg._panel.was_saved,
                        "Counter Sale Save must NOT be blocked by DL expiry",
                    )
                finally:
                    review_dlg.close()
                    review_dlg.deleteLater()
            finally:
                cs_page.close()
                cs_page.deleteLater()
                app.processEvents()

        conn = get_connection()
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM sales_invoices").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(cnt, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
