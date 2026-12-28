"""Isolated tests for Counter Sale Batch Selection -> Automatic Quantity Focus.

Covers:
1. Mouse selection of medicine and batch -> Pack/Loc/Exp/MRP/Avail populated,
   Qty automatically focused and text selected, popup stays closed.
2. Keyboard selection of medicine and batch (Arrow Up/Down + Enter, and Tab) ->
   Qty automatically focused and text selected without requiring extra Tab.
3. Escape closes batch popup without altering selection or stealing focus.
4. Typing quantity directly after batch selection and pressing Enter triggers
   Add exactly once (no duplicate additions, no accidental Save in SalesBillReviewDialog).
5. Invalid (<= 0, non-numeric) and excessive (> available stock) quantities
   are rejected without adding rows.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import Qt, QEvent, QPoint
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from database.account_roles import ensure_system_ledgers
from database.connection import get_connection, init_database
from database.financial_year import ensure_default_financial_year
from screens.counter_sale import CounterSalePage, SalesBillReviewDialog


class TestCounterSaleBatchToQtyFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.mkdtemp(prefix="pms_test_batch_qty_")
        cls.db_path = os.path.join(cls.tmp_dir, "test_batch_qty.db")
        cls._orig_env = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = cls.db_path

        cls.app = QApplication.instance() or QApplication([])
        init_database()
        ensure_system_ledgers()
        ensure_default_financial_year()
        cls._seed_database()

        cls._warning_mock = mock.MagicMock(return_value=QMessageBox.Ok)
        cls._class_patches = [
            mock.patch.object(QMessageBox, "warning", cls._warning_mock),
            mock.patch.object(QMessageBox, "information", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "critical", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
        ]
        for p in cls._class_patches:
            p.start()

        cls.page = CounterSalePage()
        cls.page.resize(1366, 768)
        cls.page.show()
        cls.page.activateWindow()
        cls.app.processEvents()
        cls.panel = cls.page._sale_panel
        cls.bar = cls.panel._entry_bar

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "page"):
            cls.page.close()
            cls.app.processEvents()
        for p in reversed(getattr(cls, "_class_patches", [])):
            p.stop()
        if cls._orig_env is not None:
            os.environ["PHARMACY_DB"] = cls._orig_env
        else:
            os.environ.pop("PHARMACY_DB", None)
        try:
            shutil.rmtree(cls.tmp_dir, ignore_errors=True)
        except Exception:
            pass

    @classmethod
    def _seed_database(cls):
        conn = get_connection()
        try:
            conn.execute("INSERT OR IGNORE INTO units (id, unit_name) VALUES (1, 'TAB')")
            conn.execute("INSERT OR IGNORE INTO companies (id, company_name, short_name) VALUES (1, 'CIPLA', 'CIP')")
            items = [
                (201, "CROCIN ADVANCE", 1, 1, "10", "SHELF-B1", 25.0),
                (202, "DOLO 650", 1, 1, "15", "SHELF-B2", 34.0),
                (203, "BIO D3 PLUS", 1, 1, "15", "RACK-C1", 341.34),
            ]
            for i_id, name, cid, uid, pack, loc, mrp in items:
                conn.execute(
                    "INSERT OR REPLACE INTO items (id, item_name, company_id, unit_id, pack_size, location, mrp) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (i_id, name, cid, uid, pack, loc, mrp),
                )
            batches = [
                (2011, 201, "CR-101", "2028-12-31", "10", 25.0, 18.0, 100.0),
                (2012, 201, "CR-102", "2029-06-30", "10", 28.0, 20.0, 40.0),
                (2021, 202, "DL-201", "2028-10-31", "15", 34.0, 24.0, 60.0),
                (2022, 202, "DL-202", "2029-03-31", "15", 36.0, 26.0, 25.0),
                (2031, 203, "KBC2402A", "2026-12-31", "15", 301.00, 215.0, 10.0),
                (2032, 203, "14253406A", "2028-07-31", "15", 341.34, 260.07, 5.0),
                (2033, 203, "14261266A", "2029-02-28", "15", 341.34, 260.07, 28.0),
            ]
            for b_id, i_id, b_no, exp, pack, mrp, rate, stock in batches:
                conn.execute(
                    "INSERT OR REPLACE INTO stock_batches "
                    "(id, item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (b_id, i_id, b_no, exp, pack, mrp, rate, rate, stock),
                )
            conn.commit()
        finally:
            conn.close()

    def setUp(self):
        self._warning_mock.reset_mock()
        self.page.show()
        self.page.setWindowState(self.page.windowState() & ~Qt.WindowMinimized | Qt.WindowActive)
        self.page.raise_()
        self.page.activateWindow()
        self.panel.reset_for_new()
        self.bar.clear()
        self.app.processEvents()

    def _flush_events(self, rounds: int = 3):
        for _ in range(rounds):
            self.app.processEvents()

    def test_01_mouse_batch_selection_focuses_and_selects_qty_then_enter_adds_once(self):
        # 1. Select medicine via item_combo popup activation
        idx = self.bar.item_combo.findData(201)
        self.bar.item_combo.setCurrentIndex(idx)
        self._flush_events()

        self.bar._focus_batch()
        self._flush_events()
        self.assertTrue(self.bar.batch_combo._popup_frame.isVisible())

        # 2. Mouse click row 1 (CR-102) in batch dropdown table
        tv = self.bar.batch_combo.table_view
        model_idx = self.bar.batch_combo._table_model.index(1, 0)
        rect = tv.visualRect(model_idx)
        QTest.mouseClick(tv.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
        self._flush_events()
        QTest.qWait(60)
        self._flush_events()

        # 3. Verify batch fields populated and popup stays closed
        self.assertFalse(self.bar.batch_combo._popup_frame.isVisible())
        self.assertEqual(self.bar.batch_combo.currentText(), "CR-102")
        self.assertEqual(self.bar.pack_edit.text(), "10")
        self.assertEqual(self.bar.location_edit.text(), "SHELF-B1")
        self.assertEqual(self.bar.expiry_edit.text(), "2029-06-30")
        self.assertEqual(self.bar.mrp_edit.text(), "28.00")
        self.assertEqual(self.bar.stock_edit.text(), "40")

        # 4. Qty has focus automatically and existing text is selected
        self.assertTrue(self.bar.qty_edit.hasFocus(), "Qty must automatically get focus after mouse batch select")
        self.assertEqual(self.bar.qty_edit.selectedText(), "1")

        # 5. Type quantity directly and press Enter
        fw = self.app.focusWidget()
        self.assertIs(fw, self.bar.qty_edit)
        QTest.keyClicks(fw, "4")
        QTest.keyClick(fw, Qt.Key_Return)
        self._flush_events()

        # 6. Exactly 1 row added with qty 4
        self.assertEqual(len(self.panel._item_rows), 1)
        self.assertEqual(self.panel._item_rows[0].batch_no, "CR-102")
        self.assertEqual(self.panel._item_rows[0].sale_qty, 4.0)

    def test_02_keyboard_batch_selection_arrow_enter_and_tab_focuses_qty(self):
        # Flow A: Arrow Down + Enter on batch -> Qty focused -> type 3 -> Enter adds once
        idx = self.bar.item_combo.findData(202)
        self.bar.item_combo.setCurrentIndex(idx)
        self._flush_events()
        self.bar._focus_batch()
        self._flush_events()

        fw = self.app.focusWidget()
        QTest.keyClick(fw, Qt.Key_Down)
        QTest.keyClick(fw, Qt.Key_Return)
        self._flush_events()
        QTest.qWait(60)
        self._flush_events()

        self.assertFalse(self.bar.batch_combo._popup_frame.isVisible())
        self.assertEqual(self.bar.batch_combo.currentText(), "DL-202")
        self.assertEqual(self.bar.pack_edit.text(), "15")
        self.assertEqual(self.bar.location_edit.text(), "SHELF-B2")
        self.assertEqual(self.bar.expiry_edit.text(), "2029-03-31")
        self.assertEqual(self.bar.mrp_edit.text(), "36.00")
        self.assertEqual(self.bar.stock_edit.text(), "25")

        self.assertTrue(self.bar.qty_edit.hasFocus(), "Qty must automatically get focus after Enter batch select")
        self.assertEqual(self.bar.qty_edit.selectedText(), "1")

        QTest.keyClicks(self.bar.qty_edit, "3")
        QTest.keyClick(self.bar.qty_edit, Qt.Key_Enter)
        self._flush_events()

        self.assertEqual(len(self.panel._item_rows), 1)
        self.assertEqual(self.panel._item_rows[0].batch_no, "DL-202")
        self.assertEqual(self.panel._item_rows[0].sale_qty, 3.0)

        # Flow B: Next medicine via Tab on batch -> Qty focused directly -> type 2 -> Enter adds once
        idx2 = self.bar.item_combo.findData(201)
        self.bar.item_combo.setCurrentIndex(idx2)
        self._flush_events()
        self.bar._focus_batch()
        self._flush_events()

        fw = self.app.focusWidget()
        QTest.keyClick(fw, Qt.Key_Tab)
        self._flush_events()

        self.assertFalse(self.bar.batch_combo._popup_frame.isVisible())
        self.assertEqual(self.bar.batch_combo.currentText(), "CR-101")
        self.assertTrue(self.bar.qty_edit.hasFocus(), "Qty must automatically get focus after Tab batch select")
        self.assertEqual(self.bar.qty_edit.selectedText(), "1")

        QTest.keyClicks(self.bar.qty_edit, "2")
        QTest.keyClick(self.bar.qty_edit, Qt.Key_Return)
        self._flush_events()

        self.assertEqual(len(self.panel._item_rows), 2)
        self.assertEqual(self.panel._item_rows[1].batch_no, "CR-101")
        self.assertEqual(self.panel._item_rows[1].sale_qty, 2.0)

    def test_03_escape_closes_popup_without_committing_or_moving_to_qty(self):
        idx = self.bar.item_combo.findData(201)
        self.bar.item_combo.setCurrentIndex(idx)
        self._flush_events()
        self.bar._focus_batch()
        self._flush_events()
        self.assertTrue(self.bar.batch_combo._popup_frame.isVisible())

        fw = self.app.focusWidget()
        QTest.keyClick(fw, Qt.Key_Escape)
        self._flush_events()
        QTest.qWait(60)
        self._flush_events()

        self.assertFalse(self.bar.batch_combo._popup_frame.isVisible())
        self.assertIsNone(self.bar.batch_combo.currentData())
        self.assertFalse(self.bar.qty_edit.hasFocus())

    def test_04_invalid_and_excessive_quantities_rejected_without_adding(self):
        idx = self.bar.item_combo.findData(202)
        self.bar.item_combo.setCurrentIndex(idx)
        self._flush_events()
        self.bar._focus_batch()
        self._flush_events()

        # Select DL-202 (available = 25)
        fw = self.app.focusWidget()
        QTest.keyClick(fw, Qt.Key_Down)
        QTest.keyClick(fw, Qt.Key_Return)
        self._flush_events()
        self.assertTrue(self.bar.qty_edit.hasFocus())

        # Invalid qty: 0
        self.bar.qty_edit.setText("0")
        QTest.keyClick(self.bar.qty_edit, Qt.Key_Return)
        self._flush_events()
        self.assertEqual(len(self.panel._item_rows), 0)
        self.assertGreaterEqual(self._warning_mock.call_count, 1)

        # Excessive qty: 999 > 25
        self._warning_mock.reset_mock()
        self.bar.qty_edit.setText("999")
        QTest.keyClick(self.bar.qty_edit, Qt.Key_Return)
        self._flush_events()
        self.assertEqual(len(self.panel._item_rows), 0)
        self.assertGreaterEqual(self._warning_mock.call_count, 1)

    def test_05_sales_bill_review_dialog_enter_in_qty_adds_once_and_does_not_save_bill(self):
        dlg = SalesBillReviewDialog(self.panel, self.page)
        dlg.show()
        dlg.activateWindow()
        self._flush_events()
        try:
            d_panel = dlg._panel
            d_bar = d_panel._entry_bar

            idx = d_bar.item_combo.findData(201)
            d_bar.item_combo.setCurrentIndex(idx)
            self._flush_events()
            d_bar._focus_batch()
            self._flush_events()

            # Select first batch via Enter
            fw = self.app.focusWidget()
            QTest.keyClick(fw, Qt.Key_Return)
            self._flush_events()

            self.assertTrue(d_bar.qty_edit.hasFocus())
            self.assertEqual(d_bar.qty_edit.selectedText(), "1")

            # Type 5 and press Enter inside Qty inside QDialog
            QTest.keyClicks(d_bar.qty_edit, "5")
            QTest.keyClick(d_bar.qty_edit, Qt.Key_Return)
            self._flush_events()

            # Item added exactly once, and dialog was NOT saved/closed!
            self.assertEqual(len(d_panel._item_rows), 1)
            self.assertEqual(d_panel._item_rows[0].sale_qty, 5.0)
            self.assertFalse(d_panel.was_saved, "Enter in Qty must NOT trigger Save Bill")
            self.assertTrue(dlg.isVisible(), "Dialog must remain open after adding item")

            # Add second medicine inside dialog via mouse batch click -> Qty focus -> Enter
            idx2 = d_bar.item_combo.findData(202)
            d_bar.item_combo.setCurrentIndex(idx2)
            self._flush_events()
            d_bar._focus_batch()
            self._flush_events()

            tv = d_bar.batch_combo.table_view
            rect = tv.visualRect(d_bar.batch_combo._table_model.index(0, 0))
            QTest.mouseClick(tv.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
            self._flush_events()
            QTest.qWait(60)
            self._flush_events()

            self.assertFalse(d_bar.batch_combo._popup_frame.isVisible())
            self.assertTrue(d_bar.qty_edit.hasFocus())
            self.assertEqual(d_bar.qty_edit.selectedText(), "1")

            QTest.keyClicks(d_bar.qty_edit, "2")
            QTest.keyClick(d_bar.qty_edit, Qt.Key_Return)
            self._flush_events()

            self.assertEqual(len(d_panel._item_rows), 2)
            self.assertEqual(d_panel._item_rows[1].sale_qty, 2.0)
            self.assertFalse(d_panel.was_saved)
            self.assertTrue(dlg.isVisible())
        finally:
            dlg.close()
            self._flush_events()

    def test_06_item_search_arrow_enter_batch_down_x2_enter_qty_and_save_sale(self):
        """End-to-end Qt key-event test: item search -> arrow -> Enter -> Down x2 -> Enter -> Qty -> Save."""
        # 1. Item search -> arrow -> Enter selects item and opens Batch dropdown
        self.bar.item_combo.setFocus()
        self.bar.item_combo.lineEdit().clear()
        self._flush_events()
        QTest.keyClicks(self.bar.item_combo.lineEdit(), "BIO D3 PLUS")
        self._flush_events()
        QTest.keyClick(self.bar.item_combo.lineEdit(), Qt.Key_Down)
        QTest.keyClick(self.bar.item_combo.lineEdit(), Qt.Key_Return)
        self._flush_events()

        self.assertEqual(self.bar.item_combo.currentData(), 203)
        self.assertTrue(self.bar.batch_combo._popup_frame.isVisible())

        # 2. Batch dropdown -> Down x2 -> Up -> Down -> Enter selects 3rd batch
        fw = self.app.focusWidget()
        QTest.keyClick(fw, Qt.Key_Down)
        QTest.keyClick(fw, Qt.Key_Down)
        self._flush_events()
        self.assertEqual(self.bar.batch_combo.table_view.currentIndex().row(), 2)
        QTest.keyClick(fw, Qt.Key_Up)
        self._flush_events()
        self.assertEqual(self.bar.batch_combo.table_view.currentIndex().row(), 1)
        QTest.keyClick(fw, Qt.Key_Down)
        self._flush_events()
        self.assertEqual(self.bar.batch_combo.table_view.currentIndex().row(), 2)
        QTest.keyClick(fw, Qt.Key_Return)
        self._flush_events()
        QTest.qWait(60)
        self._flush_events()

        self.assertFalse(self.bar.batch_combo._popup_frame.isVisible())
        self.assertEqual(self.bar.batch_combo.currentText(), "14261266A")
        self.assertEqual(self.bar.pack_edit.text(), "15")
        self.assertEqual(self.bar.location_edit.text(), "RACK-C1")
        self.assertEqual(self.bar.expiry_edit.text(), "2029-02-28")
        self.assertEqual(self.bar.mrp_edit.text(), "341.34")
        self.assertEqual(self.bar.stock_edit.text(), "28")
        self.assertTrue(self.bar.qty_edit.hasFocus())

        # 3. Type Qty -> Enter adds item to bill once
        QTest.keyClicks(self.bar.qty_edit, "2")
        QTest.keyClick(self.bar.qty_edit, Qt.Key_Return)
        self._flush_events()
        self.assertEqual(len(self.panel._item_rows), 1)
        self.assertEqual(self.panel._item_rows[0].batch_no, "14261266A")
        self.assertEqual(self.panel._item_rows[0].sale_qty, 2.0)

        # 4. Save Sale works and assigns sequential bill number
        conn = get_connection()
        try:
            before_count = conn.execute("SELECT COUNT(*) FROM sales_invoices").fetchone()[0]
        finally:
            conn.close()
        self.panel.patient_name_edit.setText("KBD TEST PATIENT")
        expected_bill_no = self.panel.bill_no_edit.text().strip()
        self.panel._commit_sale()
        self._flush_events()

        conn = get_connection()
        try:
            after_count = conn.execute("SELECT COUNT(*) FROM sales_invoices").fetchone()[0]
            saved_row = conn.execute(
                "SELECT bill_no, patient_name FROM sales_invoices ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(after_count, before_count + 1)
        self.assertIsNotNone(saved_row)
        self.assertTrue(saved_row[0].endswith(f"-{expected_bill_no}") or saved_row[0] == expected_bill_no)
        self.assertGreater(int(expected_bill_no), 0)
        self.assertEqual(saved_row[1], "KBD TEST PATIENT")
        next_bill_no = self.panel.bill_no_edit.text().strip()
        self.assertEqual(int(next_bill_no), int(expected_bill_no) + 1)

    def test_07_batch_popup_focus_safety_arrow_click_and_escape_recovery(self):
        """Popup child widgets never steal focus; Down/Return work after filter miss and arrow click."""
        self.bar.item_combo.setCurrentIndex(self.bar.item_combo.findData(203))
        self._flush_events()
        self.bar._focus_batch()
        self._flush_events()

        batch_combo = self.bar.batch_combo
        self.assertEqual(batch_combo._close_btn.focusPolicy(), Qt.NoFocus)
        self.assertEqual(batch_combo.table_view.viewport().focusPolicy(), Qt.NoFocus)

        # Key events hitting popup frame / viewport / footer still drive table selection and Enter
        batch_combo.table_view.selectRow(0)
        QTest.keyClick(batch_combo._popup_frame, Qt.Key_Down)
        self._flush_events()
        self.assertEqual(batch_combo.table_view.currentIndex().row(), 1)
        QTest.keyClick(batch_combo.table_view.viewport(), Qt.Key_Down)
        self._flush_events()
        self.assertEqual(batch_combo.table_view.currentIndex().row(), 2)
        QTest.keyClick(batch_combo._footer_bar, Qt.Key_Up)
        self._flush_events()
        self.assertEqual(batch_combo.table_view.currentIndex().row(), 1)
        QTest.keyClick(batch_combo.table_view.viewport(), Qt.Key_Return)
        self._flush_events()
        QTest.qWait(60)
        self._flush_events()
        self.assertEqual(batch_combo.currentText(), "14253406A")
        self.assertTrue(self.bar.qty_edit.hasFocus())

        # Clicking batch arrow opens popup cleanly without closing immediately
        QTest.mouseClick(
            batch_combo,
            Qt.LeftButton,
            Qt.NoModifier,
            batch_combo.rect().topRight() - QPoint(8, -batch_combo.height() // 2),
        )
        self._flush_events()
        self.assertTrue(batch_combo._popup_frame.isVisible())

        # Escape closes without changing committed batch
        QTest.keyClick(self.app.focusWidget(), Qt.Key_Down)
        self._flush_events()
        QTest.keyClick(self.app.focusWidget(), Qt.Key_Escape)
        self._flush_events()
        self.assertFalse(batch_combo._popup_frame.isVisible())
        self.assertEqual(batch_combo.currentText(), "14253406A")

        # Unmatched filter -> Return -> clear -> Down -> Return selects batch cleanly
        QTest.mouseClick(batch_combo.lineEdit(), Qt.LeftButton)
        self._flush_events()
        batch_combo.lineEdit().selectAll()
        QTest.keyClicks(batch_combo.lineEdit(), "ZZZ")
        self._flush_events()
        QTest.keyClick(batch_combo.lineEdit(), Qt.Key_Return)
        self._flush_events()
        batch_combo.lineEdit().selectAll()
        QTest.keyClick(batch_combo.lineEdit(), Qt.Key_Backspace)
        batch_combo.lineEdit().textEdited.emit("")
        self._flush_events()
        batch_combo.table_view.clearSelection()
        batch_combo.table_view.setCurrentIndex(batch_combo.table_view.model().index(-1, -1))
        QTest.keyClick(batch_combo.lineEdit(), Qt.Key_Down)
        self._flush_events()
        QTest.keyClick(batch_combo.lineEdit(), Qt.Key_Return)
        self._flush_events()
        QTest.qWait(60)
        self._flush_events()
        self.assertEqual(batch_combo.currentText(), "KBC2402A")
        self.assertTrue(self.bar.qty_edit.hasFocus())


if __name__ == "__main__":
    unittest.main()
