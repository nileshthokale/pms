"""Regression tests confirming complete removal of Hold Bill feature."""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import QApplication, QPushButton

import screens
from screens.counter_sale import CounterSalePage, _SaleDialog, _SalePanel
from ui.menu_data import MENUS


class TestHoldBillRemoved(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp_dir = tempfile.mkdtemp(prefix="pms_test_no_hold_")
        cls.db_path = os.path.join(cls.tmp_dir, "copy_with_old_hold.db")
        cls._orig_db = os.environ.get("PHARMACY_DB")

        # Copy real DB (contains dormant hold_bills + hold_bill_items rows)
        src = os.path.join(ROOT, "data", "pharmacy.db")
        shutil.copy2(src, cls.db_path)
        os.environ["PHARMACY_DB"] = cls.db_path

        cls.page = CounterSalePage()
        cls.page.resize(1366, 768)
        cls.page.show()
        cls.app.processEvents()

    @classmethod
    def tearDownClass(cls):
        cls.page.close()
        cls.app.processEvents()
        if cls._orig_db is not None:
            os.environ["PHARMACY_DB"] = cls._orig_db
        else:
            os.environ.pop("PHARMACY_DB", None)
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    def test_01_sales_menu_has_no_hold_bill(self):
        self.assertNotIn("Hold Bill", MENUS["Sales"])
        self.assertIn("New Bill", MENUS["Sales"])
        self.assertIn("Patient Bill History", MENUS["Sales"])
        self.assertIn("Day End", MENUS["Sales"])

    def test_02_hold_bill_modules_removed(self):
        self.assertFalse(os.path.exists(os.path.join(ROOT, "screens", "hold_bill.py")))
        self.assertFalse(os.path.exists(os.path.join(ROOT, "database", "hold_bill_dao.py")))
        self.assertFalse(hasattr(screens, "HoldBillPage"))
        self.assertNotIn("HoldBillPage", screens.__all__)

    def test_03_new_bill_has_no_hold_button_or_logic(self):
        btn_texts = [b.text().strip() for b in self.page.findChildren(QPushButton)]
        self.assertNotIn("Hold Bill", btn_texts)
        self.assertIn("Save Sale", btn_texts)
        self.assertIn("Cancel", btn_texts)

        # Hold logic removed from panel, dialog, and page
        self.assertFalse(hasattr(_SalePanel, "held"))
        self.assertFalse(hasattr(_SalePanel, "_on_hold"))
        self.assertFalse(hasattr(_SalePanel, "load_hold"))
        self.assertFalse(hasattr(_SalePanel, "was_held"))
        self.assertFalse(hasattr(_SalePanel, "_populate_hold_bill"))
        self.assertFalse(hasattr(_SaleDialog, "was_held"))
        self.assertFalse(hasattr(self.page, "open_sale_dialog_with_hold"))
        self.assertFalse(hasattr(self.page, "_on_sale_held"))

        # Ctrl+H remains Challan (NOT Hold Bill)
        shortcuts = {s.key().toString() for s in self.page.findChildren(QShortcut)}
        self.assertIn("Ctrl+H", shortcuts)
        self.assertIn("Challan: [Ctrl+H]", self.page._shortcuts_label.text())
        self.assertNotIn("Hold", self.page._shortcuts_label.text())

    def test_04_open_bills_multi_bill_feature_kept(self):
        self.assertTrue(hasattr(self.page, "_open_bills"))
        self.assertTrue(hasattr(self.page, "_refresh_open_bill_cards"))
        self.assertTrue(hasattr(self.page, "_on_add_bill"))

    def test_05_old_hold_tables_untouched_and_app_clean(self):
        conn = sqlite3.connect(self.db_path)
        try:
            hb_cnt = conn.execute("SELECT COUNT(*) FROM hold_bills").fetchone()[0]
            hbi_cnt = conn.execute("SELECT COUNT(*) FROM hold_bill_items").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(hb_cnt, 1)
        self.assertEqual(hbi_cnt, 1)
        self.assertNotIn("hold_bill_id", self.page._sale_panel.draft_state())


if __name__ == "__main__":
    unittest.main()
