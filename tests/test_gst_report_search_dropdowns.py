"""UI tests for searchable GST Report dropdowns (Item, Supplier, Company)."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QComboBox

from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import init_database
from database.gst_report_dao import GSTReportDAO
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO
from screens.gst_report import GSTReportPage
from ui.components import ReportFilterSearchCombo


class TestGSTReportSearchDropdowns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp_dir = tempfile.mkdtemp(prefix="pms_test_gst_search_")
        cls.db_path = os.path.join(cls.tmp_dir, "gst_search.db")
        cls._orig_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = cls.db_path
        init_database()
        ensure_system_ledgers()

        cls.unit_id = UnitDAO.insert("TABLET")
        cls.comp_sun = CompanyDAO.insert("SUN PHARMACEUTICALS", "SUN")
        cls.comp_cipla = CompanyDAO.insert("CIPLA LIMITED", "CIP")
        cls.comp_abbott = CompanyDAO.insert("ABBOTT HEALTHCARE", "ABB")

        cls.sup_bharat_surg = SupplierDAO.insert("BHARAT SURGICALS")
        cls.sup_bharat_ag = SupplierDAO.insert("BHARAT AGENCIES")
        cls.sup_surya = SupplierDAO.insert("SURYA PHARMA")

        cls.item_para = ItemDAO.insert(
            item_name="PARACETAMOL 650",
            unit_id=cls.unit_id,
            company_id=cls.comp_sun,
            pack_size="10",
        )
        cls.item_amox = ItemDAO.insert(
            item_name="AMOXICILLIN 500",
            unit_id=cls.unit_id,
            company_id=cls.comp_cipla,
            pack_size="10",
        )
        cls.item_pan = ItemDAO.insert(
            item_name="PANTOPRAZOLE DSR",
            unit_id=cls.unit_id,
            company_id=cls.comp_abbott,
            pack_size="10",
        )

        # Seed purchases for filtering verification
        cls._add_purchase("PV-1", "INV-1", cls.sup_bharat_surg, cls.item_para, 100.0, 5.0)
        cls._add_purchase("PV-2", "INV-2", cls.sup_bharat_ag, cls.item_amox, 200.0, 12.0)
        cls._add_purchase("PV-3", "INV-3", cls.sup_surya, cls.item_pan, 300.0, 18.0)

        cls.page = GSTReportPage()
        cls.page.resize(1366, 768)
        cls.page.show()
        cls.app.processEvents()

    @classmethod
    def _add_purchase(cls, vno, ino, supplier_id, item_id, taxable, gst_pct):
        gst_amt = round(taxable * gst_pct / 100.0, 2)
        net = round(taxable + gst_amt, 2)
        PurchaseDAO.insert_invoice(
            voucher_no=vno,
            voucher_date="2026-04-10",
            voucher_time="",
            purchase_type="Credit",
            supplier_id=supplier_id,
            invoice_no=ino,
            invoice_date="2026-04-10",
            invoice_net_amount=net,
            bill_discount=0.0,
            due_date="",
            total_amount=taxable,
            gst_amount=gst_amt,
            debit_note_amount=0.0,
            other_amount=0.0,
            paid_amount=0.0,
            round_off=0.0,
            net_amount=net,
            remarks="",
            items=[{
                "item_id": item_id,
                "pack_size": "10",
                "pay_qty": 1.0,
                "free_qty": 0.0,
                "batch_no": f"B-{vno}",
                "expiry": "12/28",
                "rate": taxable,
                "mrp": taxable + 20.0,
                "discount": 0.0,
                "gst_percent": gst_pct,
                "gst_amount": gst_amt,
                "amount": taxable,
                "purchase_rate": taxable,
                "net_rate": taxable,
                "pp": taxable,
            }],
        )

    @classmethod
    def tearDownClass(cls):
        cls.page.close()
        cls.app.processEvents()
        if cls._orig_db is not None:
            os.environ["PHARMACY_DB"] = cls._orig_db
        else:
            os.environ.pop("PHARMACY_DB", None)
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    def setUp(self):
        self.page._on_clear()
        self.app.processEvents()

    def _click_combo(self, combo: ReportFilterSearchCombo):
        line = combo.lineEdit()
        evt = QMouseEvent(
            QEvent.MouseButtonPress,
            QPointF(10, 10),
            QPointF(10, 10),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        combo.eventFilter(line, evt)

    def _completer_texts(self, combo: ReportFilterSearchCombo) -> list[str]:
        model = combo._completer_model
        return [model.index(r, 0).data(Qt.DisplayRole) for r in range(model.rowCount())]

    def test_01_components_and_default_all(self):
        for combo in (self.page.item_combo, self.page.supplier_combo, self.page.company_combo):
            self.assertIsInstance(combo, ReportFilterSearchCombo)
            self.assertTrue(combo.isEditable())
            self.assertFalse(combo._prefix_only)
            self.assertEqual(combo.itemText(0), "All")
            self.assertIsNone(combo.itemData(0))
            self.assertEqual(combo.currentIndex(), 0)
            self.assertEqual(combo.currentText(), "All")
            self.assertIsNone(combo.currentData())
        # gst_combo intentionally untouched as plain QComboBox
        self.assertIs(type(self.page.gst_combo), QComboBox)
        self.assertEqual(self.page._table.rowCount(), 3)

    def test_02_supplier_contains_search_and_filter(self):
        combo = self.page.supplier_combo
        self._click_combo(combo)
        combo.lineEdit().setText("bhara")
        combo._on_text_edited("bhara")
        texts = self._completer_texts(combo)
        self.assertEqual(texts, ["BHARAT AGENCIES", "BHARAT SURGICALS"])

        # Keyboard Down -> Enter selects BHARAT SURGICALS (row 1)
        down = QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier)
        enter = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
        combo.eventFilter(combo.lineEdit(), down)
        combo.eventFilter(combo.lineEdit(), down)
        combo.eventFilter(combo.lineEdit(), enter)
        self.app.processEvents()

        self.assertEqual(combo.currentText(), "BHARAT SURGICALS")
        self.assertEqual(combo.currentData(), self.sup_bharat_surg)

        self.page._on_generate()
        self.assertEqual(self.page._table.rowCount(), 1)
        self.assertEqual(self.page._table.item(0, 4).text(), "BHARAT SURGICALS")

    def test_03_item_contains_search_and_filter(self):
        combo = self.page.item_combo
        self._click_combo(combo)
        # Middle substring match ("cetam" inside "PARACETAMOL 650 (TABLET)")
        combo.lineEdit().setText("cetam")
        combo._on_text_edited("cetam")
        texts = self._completer_texts(combo)
        self.assertEqual(texts, ["PARACETAMOL 650 (TABLET)"])

        down = QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier)
        enter = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
        combo.eventFilter(combo.lineEdit(), down)
        combo.eventFilter(combo.lineEdit(), enter)
        self.app.processEvents()

        self.assertEqual(combo.currentData(), self.item_para)
        self.page._on_generate()
        self.assertEqual(self.page._table.rowCount(), 1)
        self.assertEqual(self.page._table.item(0, 5).text(), "PARACETAMOL 650")

    def test_04_company_contains_search_and_filter(self):
        combo = self.page.company_combo
        self._click_combo(combo)
        # Substring match ("health" inside "ABBOTT HEALTHCARE")
        combo.lineEdit().setText("health")
        combo._on_text_edited("health")
        texts = self._completer_texts(combo)
        self.assertEqual(texts, ["ABBOTT HEALTHCARE"])

        down = QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier)
        enter = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
        combo.eventFilter(combo.lineEdit(), down)
        combo.eventFilter(combo.lineEdit(), enter)
        self.app.processEvents()

        self.assertEqual(combo.currentData(), self.comp_abbott)
        self.page._on_generate()
        self.assertEqual(self.page._table.rowCount(), 1)
        self.assertEqual(self.page._table.item(0, 6).text(), "ABBOTT HEALTHCARE")

    def test_05_escape_restores_previous_selection(self):
        combo = self.page.supplier_combo
        # Select BHARAT SURGICALS first
        idx = combo.findData(self.sup_bharat_surg)
        combo.setCurrentIndex(idx)
        self.assertEqual(combo.currentData(), self.sup_bharat_surg)

        # Click (clears text), type something else, then press Escape
        self._click_combo(combo)
        combo.lineEdit().setText("surya")
        combo._on_text_edited("surya")
        esc = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        combo.eventFilter(combo.lineEdit(), esc)
        self.app.processEvents()

        self.assertEqual(combo.currentText(), "BHARAT SURGICALS")
        self.assertEqual(combo.currentData(), self.sup_bharat_surg)
        popup = combo._completer.popup()
        self.assertFalse(popup.isVisible())

    def test_06_clear_text_returns_to_all(self):
        combo = self.page.company_combo
        combo.setCurrentIndex(combo.findData(self.comp_cipla))
        self.assertEqual(combo.currentData(), self.comp_cipla)

        self._click_combo(combo)
        combo._on_text_edited("")
        self.assertIsNone(combo.currentData())
        combo.eventFilter(combo.lineEdit(), QEvent(QEvent.FocusOut))
        self.assertEqual(combo.currentIndex(), 0)
        self.assertEqual(combo.currentText(), "All")
        self.assertIsNone(combo.currentData())

        self.page._on_generate()
        self.assertEqual(self.page._table.rowCount(), 3)

    def test_07_popup_height_and_width_limits_and_no_db_query_on_type(self):
        # Populate with realistic scale: 2,000 items
        combo = self.page.item_combo
        t0 = time.perf_counter()
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("All", None)
        for i in range(2000):
            combo.addItem(f"MEDICINE ITEM {i:04d} (TABLET)", i + 1000, raw_name=f"MEDICINE ITEM {i:04d}")
        combo.setCurrentIndex(0)
        combo.blockSignals(False)
        load_ms = (time.perf_counter() - t0) * 1000.0

        with mock.patch.object(GSTReportDAO, "get_filter_options") as m_opt:
            t1 = time.perf_counter()
            combo.lineEdit().setText("012")
            combo._on_text_edited("012")
            type_ms = (time.perf_counter() - t1) * 1000.0
            self.assertEqual(m_opt.call_count, 0)

        popup = combo._completer.popup()
        self.assertTrue(popup.isVisible())
        self.assertLessEqual(popup.height(), 318)
        self.assertLessEqual(popup.width(), 480)
        self.assertEqual(combo._completer.maxVisibleItems(), 12)
        self.assertLess(load_ms, 2000.0)
        self.assertLess(type_ms, 500.0)
        popup.hide()

        # Restore original filter options for subsequent tests
        self.page._load_filter_options()


if __name__ == "__main__":
    unittest.main()
