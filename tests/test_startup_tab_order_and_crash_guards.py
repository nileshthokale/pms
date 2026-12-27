"""Tests for safe_set_tab_order, legacy AM/PM sale_time editing, history None guard, and global excepthook."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import qInstallMessageHandler, QtMsgType
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QPushButton, QWidget

import main as app_main
from database import auth
from database.connection import init_database
from database.financial_year import ensure_default_financial_year
from ui.components import safe_set_tab_order, setup_form_navigation


class TestStartupTabOrderAndCrashGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls._db_path = os.path.join(cls._tmp.name, "tab_guard_test.db")
        cls._prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = cls._db_path
        cls._app = QApplication.instance() or QApplication([])
        init_database()
        ensure_default_financial_year()
        auth.ensure_auth_schema()
        cls._prev_user = auth.session.user
        auth.session.user = {"id": 1, "username": "admin", "role": auth.ROLE_ADMIN, "is_active": 1}

    @classmethod
    def tearDownClass(cls):
        auth.session.user = cls._prev_user
        if cls._prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = cls._prev_db
        cls._tmp.cleanup()

    def _capture_tab_warnings(self, fn):
        warnings = []

        def handler(mode, _ctx, msg):
            if mode in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
                if "setTabOrder" in msg:
                    warnings.append(msg)

        prev = qInstallMessageHandler(handler)
        try:
            result = fn()
            self._app.processEvents()
        finally:
            qInstallMessageHandler(prev)
        return result, warnings

    def test_safe_set_tab_order_skips_different_windows_without_warning(self):
        w1 = QWidget()
        w2 = QWidget()
        a = QLineEdit(w1)
        b = QLineEdit(w2)
        ok, warnings = self._capture_tab_warnings(lambda: safe_set_tab_order(a, b))
        self.assertFalse(ok)
        self.assertEqual(warnings, [])

        c = QLineEdit(w1)
        ok2, warnings2 = self._capture_tab_warnings(lambda: safe_set_tab_order(a, c))
        self.assertTrue(ok2)
        self.assertEqual(warnings2, [])

    def test_setup_form_navigation_defers_unparented_buttons_without_warning(self):
        def build():
            dlg = QDialog()
            f1 = QLineEdit(dlg)
            f2 = QLineEdit(dlg)
            save_btn = QPushButton("Save")
            cancel_btn = QPushButton("Cancel")
            setup_form_navigation([f1, f2], save_btn=save_btn, cancel_btn=cancel_btn)
            dlg.close()

        _, warnings = self._capture_tab_warnings(build)
        self.assertEqual(warnings, [])

    def test_counter_sale_review_dialog_zero_settaborder_warnings_and_ampm_time(self):
        from screens.counter_sale import CounterSalePage, SalesBillReviewDialog

        def run():
            page = CounterSalePage()
            dlg = SalesBillReviewDialog(page._sale_panel, parent=page)
            dlg.show()
            self._app.processEvents()
            # Legacy 12-hour AM/PM time formats must pass time validation;
            # invalid times like 99:99 must still be rejected.
            seen_warns = []
            from types import SimpleNamespace
            dlg._panel.customer_combo.addItem("WALKIN", 1)
            dlg._panel.customer_combo.setCurrentIndex(dlg._panel.customer_combo.count() - 1)
            dlg._panel._item_rows = [SimpleNamespace(
                item_id=1, item_name="X", stock_batch_id=1,
                batch_no="B1", expiry="2099-01-01", sale_qty=1,
                mrp=10.0, discount_amount=0.0, amount=10.0,
                to_dict=lambda: {},
            )]
            with patch("screens.counter_sale.QMessageBox.warning", side_effect=lambda _p, _t, m: seen_warns.append(m)), \
                 patch("screens.counter_sale.fy_view.confirm_transaction_date", return_value=True), \
                 patch.object(dlg._panel, "_validate_sale_items", return_value=True), \
                 patch.object(dlg._panel, "_recalc_totals", return_value=None):
                dlg._panel.sale_time_edit.setText("11:25 AM")
                self.assertTrue(dlg._panel._validate_for_commit())
                self.assertFalse(any("HH:MM" in w for w in seen_warns), seen_warns)

                seen_warns.clear()
                dlg._panel.sale_time_edit.setText("7:23 PM")
                self.assertTrue(dlg._panel._validate_for_commit())
                self.assertFalse(any("HH:MM" in w for w in seen_warns), seen_warns)

                seen_warns.clear()
                dlg._panel.sale_time_edit.setText("99:99")
                self.assertFalse(dlg._panel._validate_for_commit())
                self.assertTrue(any("HH:MM" in w for w in seen_warns), seen_warns)

            # Empty/None cell in history table must return None safely
            page._hist_table.setRowCount(1)
            page._hist_table.setItem(0, 0, None)
            page._hist_table.selectRow(0)
            self.assertIsNone(page._selected_history_id())

            dlg.close()
            page.close()

        _, warnings = self._capture_tab_warnings(run)
        self.assertEqual(warnings, [])

    def test_global_exception_handler_logs_and_shows_dialog(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_file = os.path.join(tmpdir, "pms_errors.log")
            with patch.object(app_main, "_error_log_path", return_value=log_file), \
                 patch("main.QMessageBox.critical") as mock_crit:
                logged = app_main._log_unhandled_exception(
                    RuntimeError, RuntimeError("boom test"), None, context="unit_test"
                )
                app_main._show_error_dialog(RuntimeError, RuntimeError("boom test"), logged)
            self.assertTrue(os.path.exists(log_file))
            content = open(log_file, encoding="utf-8").read()
            self.assertIn("RuntimeError: boom test", content)
            mock_crit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
