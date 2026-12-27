"""Tests for Empty Tax Items filter and Bulk GST Assignment in Item Master.

Covers:
1. ``is_item_tax_empty`` helper (blank/None, unmapped legacy codes 1/4/15,
   ZERO GST '0' as assigned, verified legacy codes and GST rates).
2. ``ItemDAO.search(..., empty_tax_only=True)``, ``get_empty_tax_items()``,
   ``count_empty_tax_items()``, and ``bulk_update_tax_structure()``.
3. ``ItemMasterPage`` UI: live ``Empty Tax Items (N)`` toggle, checkboxes,
   Select All / Clear Selection, explicit GST selection guard, confirmation
   prompt with count & rate, live refresh after bulk assignment, and Day/Night
   ``refresh_theme()`` support.

Every test runs against a disposable temporary database; ``data/pharmacy.db``
is never opened or modified.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HAS_PYSIDE6 = False
_PYSIDE_SKIP_REASON = "PySide6 not available"
try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QMessageBox

    HAS_PYSIDE6 = True
except ImportError:  # pragma: no cover - environment dependent
    pass


def _fresh_db(tag: str) -> str:
    db_path = os.path.join(
        tempfile.gettempdir(), f"pharmacy_empty_tax_bulk_{tag}.db"
    )
    for suffix in ("", "-wal", "-shm"):
        stale = db_path + suffix
        if os.path.exists(stale):
            os.remove(stale)
    os.environ["PHARMACY_DB"] = db_path
    return db_path


class _DBBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_path = _fresh_db(cls.__name__)
        from database import auth
        from database.connection import init_database

        init_database()
        auth.ensure_auth_schema()

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("PHARMACY_DB", None)

    def setUp(self):
        from database.connection import get_connection

        conn = get_connection()
        for table in (
            "item_ingredients",
            "items",
            "drugs",
            "units",
            "companies",
            "categories",
        ):
            conn.execute(f'DELETE FROM "{table}"')
        conn.commit()
        conn.close()


class IsItemTaxEmptyTests(unittest.TestCase):
    def test_01_blank_and_none_are_empty_even_with_legacy_id(self):
        from database.item_dao import is_item_tax_empty

        self.assertTrue(is_item_tax_empty(""))
        self.assertTrue(is_item_tax_empty("   "))
        self.assertTrue(is_item_tax_empty(None))
        # VAT-only item (blank tax_structure, preserved legacy_tax_id=6)
        self.assertTrue(is_item_tax_empty("", 6))
        self.assertTrue(is_item_tax_empty(None, 12))

    def test_02_unmapped_legacy_codes_and_unknown_text_are_empty(self):
        from database.item_dao import is_item_tax_empty

        for code in ("1", "4", "15"):
            with self.subTest(code=code):
                self.assertTrue(is_item_tax_empty(code))
                self.assertTrue(is_item_tax_empty(code, int(code)))
        self.assertTrue(is_item_tax_empty("VAT @ 12.50%"))
        self.assertTrue(is_item_tax_empty("UNKNOWN"))

    def test_03_zero_gst_and_valid_gst_rates_are_not_empty(self):
        from database.item_dao import is_item_tax_empty

        for rate in ("0", "5", "12", "18", "28"):
            with self.subTest(rate=rate):
                self.assertFalse(is_item_tax_empty(rate))
                self.assertFalse(is_item_tax_empty(rate, None))

    def test_04_verified_legacy_codes_resolve_and_are_not_empty(self):
        from database.item_dao import is_item_tax_empty

        for code in ("2", "6", "7", "11", "12", "13", "14"):
            with self.subTest(code=code):
                self.assertFalse(is_item_tax_empty(code, int(code)))


class ItemDAOBulkAndFilterTests(_DBBase):
    def _seed_mixed_items(self) -> dict[str, int]:
        from database.category_dao import CategoryDAO
        from database.connection import get_connection
        from database.item_dao import ItemDAO

        self.cat_a = CategoryDAO.create_category("Cat Alpha")
        self.cat_b = CategoryDAO.create_category("Cat Beta")

        ids = {
            "blank_a": ItemDAO.insert(
                "BLANK ITEM A", tax_structure="", legacy_tax_id=6,
                category_id=self.cat_a,
            ),
            "null_b": ItemDAO.insert(
                "NULL ITEM B", tax_structure="", category_id=self.cat_b,
            ),
            "legacy1": ItemDAO.insert(
                "RABECAP 20", tax_structure="1", legacy_tax_id=1,
                category_id=self.cat_a,
            ),
            "legacy4": ItemDAO.insert(
                "NORTRYPTOMER", tax_structure="4", legacy_tax_id=4,
            ),
            "legacy15": ItemDAO.insert(
                "TOLEX-DMR", tax_structure="15", legacy_tax_id=15,
            ),
            "zero_gst": ItemDAO.insert(
                "ZERO TAX ITEM", tax_structure="0",
            ),
            "gst5": ItemDAO.insert(
                "GST FIVE ITEM", tax_structure="5",
            ),
            "verified12": ItemDAO.insert(
                "VERIFIED TWELVE", tax_structure="12", legacy_tax_id=12,
            ),
        }
        conn = get_connection()
        conn.execute(
            "UPDATE items SET tax_structure = NULL WHERE id = ?",
            (ids["null_b"],),
        )
        conn.commit()
        conn.close()
        return ids

    def test_10_count_and_filter_empty_tax_items(self):
        from database.item_dao import ItemDAO

        ids = self._seed_mixed_items()
        self.assertEqual(ItemDAO.count_empty_tax_items(), 5)

        empty_rows = ItemDAO.get_empty_tax_items()
        empty_names = {r["item_name"] for r in empty_rows}
        self.assertEqual(
            empty_names,
            {"BLANK ITEM A", "NULL ITEM B", "RABECAP 20", "NORTRYPTOMER", "TOLEX-DMR"},
        )
        self.assertNotIn("ZERO TAX ITEM", empty_names)
        self.assertNotIn("GST FIVE ITEM", empty_names)
        self.assertNotIn("VERIFIED TWELVE", empty_names)

        # Combine text search + empty_tax_only
        prefixed = ItemDAO.search("RAB", empty_tax_only=True)
        self.assertEqual([r["id"] for r in prefixed], [ids["legacy1"]])

        # Combine category filter + empty_tax_only
        cat_a_empty = ItemDAO.search("", category_id=self.cat_a, empty_tax_only=True)
        self.assertEqual(
            {r["id"] for r in cat_a_empty},
            {ids["blank_a"], ids["legacy1"]},
        )

    def test_11_bulk_update_validates_tax_value(self):
        from database.item_dao import ItemDAO

        ids = self._seed_mixed_items()
        for bad in ("", "   ", None, "1", "6", "15", "10", "GST @ 5%", 5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ItemDAO.bulk_update_tax_structure([ids["blank_a"]], bad)  # type: ignore[arg-type]
        self.assertEqual(ItemDAO.get_by_id(ids["blank_a"])["tax_structure"], "")
        self.assertEqual(ItemDAO.get_by_id(ids["blank_a"])["legacy_tax_id"], 6)

    def test_12_bulk_update_updates_selected_only_and_clears_provenance(self):
        from database.item_dao import ItemDAO

        ids = self._seed_mixed_items()
        target_ids = [ids["blank_a"], ids["legacy1"], ids["legacy1"]]
        updated = ItemDAO.bulk_update_tax_structure(target_ids, "12")
        self.assertEqual(updated, 2)

        for key in ("blank_a", "legacy1"):
            row = ItemDAO.get_by_id(ids[key])
            self.assertEqual(row["tax_structure"], "12")
            self.assertIsNone(row["legacy_tax_id"])

        # Unselected items are completely untouched
        self.assertEqual(ItemDAO.get_by_id(ids["legacy4"])["tax_structure"], "4")
        self.assertEqual(ItemDAO.get_by_id(ids["legacy4"])["legacy_tax_id"], 4)
        self.assertEqual(ItemDAO.get_by_id(ids["verified12"])["legacy_tax_id"], 12)
        self.assertEqual(ItemDAO.count_empty_tax_items(), 3)

    def test_13_bulk_update_empty_list_and_zero_gst(self):
        from database.item_dao import ItemDAO

        ids = self._seed_mixed_items()
        self.assertEqual(ItemDAO.bulk_update_tax_structure([], "5"), 0)

        updated = ItemDAO.bulk_update_tax_structure([ids["legacy15"]], "0")
        self.assertEqual(updated, 1)
        row = ItemDAO.get_by_id(ids["legacy15"])
        self.assertEqual(row["tax_structure"], "0")
        self.assertIsNone(row["legacy_tax_id"])
        self.assertEqual(ItemDAO.count_empty_tax_items(), 4)

    def test_14_bulk_update_rolls_back_on_error(self):
        from database.connection import get_connection
        from database.item_dao import ItemDAO

        ids = self._seed_mixed_items()
        real_conn = get_connection()
        call_count = 0

        class _FailMidwayConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                nonlocal call_count
                if sql.startswith("UPDATE items"):
                    call_count += 1
                    if call_count == 2:
                        raise RuntimeError("simulated mid-transaction error")
                return self._inner.execute(sql, params)

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                return self._inner.rollback()

            def close(self):
                return self._inner.close()

        # Pass > 500 IDs (deduplicated) so two UPDATE chunks run in one transaction
        extra_ids = [ItemDAO.insert(f"EXTRA {i}", tax_structure="") for i in range(505)]
        all_target_ids = [ids["blank_a"]] + extra_ids
        with mock.patch(
            "database.item_dao.get_connection",
            return_value=_FailMidwayConn(real_conn),
        ):
            with self.assertRaises(RuntimeError):
                ItemDAO.bulk_update_tax_structure(all_target_ids, "18")

        # First chunk must have rolled back cleanly
        self.assertEqual(ItemDAO.get_by_id(ids["blank_a"])["tax_structure"], "")
        self.assertEqual(ItemDAO.get_by_id(ids["blank_a"])["legacy_tax_id"], 6)


@unittest.skipUnless(HAS_PYSIDE6, _PYSIDE_SKIP_REASON)
class ItemMasterBulkUITests(_DBBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        from ui import theme as live_theme

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        from pathlib import Path

        theme_file = Path(self._tmp.name) / "theme.json"
        p = mock.patch.object(live_theme, "_THEME_FILE", theme_file)
        p.start()
        self.addCleanup(p.stop)
        live_theme.theme_manager.set_mode("light", notify=False)

    def _seed_ui_items(self) -> dict[str, int]:
        from database.item_dao import ItemDAO

        return {
            "empty1": ItemDAO.insert("AMOX EMPTY", tax_structure="", legacy_tax_id=6),
            "empty2": ItemDAO.insert("RABECAP 20", tax_structure="1", legacy_tax_id=1),
            "empty3": ItemDAO.insert("TOLEX-DMR", tax_structure="15", legacy_tax_id=15),
            "zero": ItemDAO.insert("ZERO ITEM", tax_structure="0"),
            "gst5": ItemDAO.insert("DOLOFORCE", tax_structure="5"),
        }

    def _make_page(self):
        from screens.item_master import ItemMasterPage

        page = ItemMasterPage()
        self.addCleanup(page.deleteLater)
        page.resize(1200, 700)
        page.show()
        self.app.processEvents()
        return page

    def test_20_empty_tax_toggle_shows_live_count_and_filters(self):
        self._seed_ui_items()
        page = self._make_page()

        self.assertEqual(page._empty_tax_btn.text(), "Empty Tax Items (3)")
        self.assertEqual(page._table.rowCount(), 5)
        self.assertEqual(page._bulk_tax_combo.currentData(), None)

        # Toggle Empty Tax filter ON
        page._empty_tax_btn.setChecked(True)
        self.app.processEvents()
        self.assertEqual(page._table.rowCount(), 3)
        shown = {page._table.item(r, 1).text() for r in range(page._table.rowCount())}
        self.assertEqual(shown, {"AMOX EMPTY", "RABECAP 20", "TOLEX-DMR"})

        # Combine with text search
        page._search_edit.setText("RAB")
        page._on_search()
        self.app.processEvents()
        self.assertEqual(page._table.rowCount(), 1)
        self.assertEqual(page._table.item(0, 1).text(), "RABECAP 20")

        # Toggle Empty Tax filter OFF
        page._search_edit.clear()
        page._empty_tax_btn.setChecked(False)
        self.app.processEvents()
        self.assertEqual(page._table.rowCount(), 5)

    def test_21_select_all_clear_and_validation_guards(self):
        from database.item_dao import ItemDAO

        ids = self._seed_ui_items()
        page = self._make_page()
        page._empty_tax_btn.setChecked(True)
        self.app.processEvents()

        # Assign with nothing checked -> info prompt, no DB change
        with mock.patch.object(QMessageBox, "information", return_value=QMessageBox.Ok) as m_info:
            page._on_bulk_assign_tax()
            m_info.assert_called_once()
        self.assertEqual(ItemDAO.count_empty_tax_items(), 3)

        # Select All -> 3 selected
        page._on_select_all()
        self.assertEqual(page._selected_count_lbl.text(), "3 selected")

        # Assign without choosing a GST rate -> warning prompt, no DB change
        with mock.patch.object(QMessageBox, "warning", return_value=QMessageBox.Ok) as m_warn:
            page._on_bulk_assign_tax()
            m_warn.assert_called_once()
        self.assertEqual(ItemDAO.get_by_id(ids["empty2"])["tax_structure"], "1")

        # Clear Selection -> 0 selected
        page._on_clear_selection()
        self.assertEqual(page._selected_count_lbl.text(), "0 selected")

    def test_22_bulk_assign_confirmation_cancel_and_accept(self):
        from database.item_dao import ItemDAO

        ids = self._seed_ui_items()
        page = self._make_page()
        page._empty_tax_btn.setChecked(True)
        self.app.processEvents()

        # Check two rows (AMOX EMPTY and RABECAP 20)
        for row in range(page._table.rowCount()):
            if page._table.item(row, 1).text() in ("AMOX EMPTY", "RABECAP 20"):
                page._table.item(row, 0).setCheckState(Qt.Checked)
        self.assertEqual(page._selected_count_lbl.text(), "2 selected")

        idx_12 = page._bulk_tax_combo.findData("12")
        self.assertGreater(idx_12, 0)
        page._bulk_tax_combo.setCurrentIndex(idx_12)

        # Cancel confirmation -> DB untouched
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.No) as m_q:
            page._on_bulk_assign_tax()
            m_q.assert_called_once()
            prompt_text = m_q.call_args[0][2]
            self.assertIn("2", prompt_text)
            self.assertIn("12%", prompt_text)
        self.assertEqual(ItemDAO.count_empty_tax_items(), 3)

        # Accept confirmation -> updates only the 2 checked items & refreshes UI
        with (
            mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            mock.patch.object(QMessageBox, "information", return_value=QMessageBox.Ok),
        ):
            page._on_bulk_assign_tax()
        self.app.processEvents()

        self.assertEqual(ItemDAO.get_by_id(ids["empty1"])["tax_structure"], "12")
        self.assertIsNone(ItemDAO.get_by_id(ids["empty1"])["legacy_tax_id"])
        self.assertEqual(ItemDAO.get_by_id(ids["empty2"])["tax_structure"], "12")
        self.assertIsNone(ItemDAO.get_by_id(ids["empty2"])["legacy_tax_id"])
        # Untouched empty item stays unmapped
        self.assertEqual(ItemDAO.get_by_id(ids["empty3"])["tax_structure"], "15")
        self.assertEqual(ItemDAO.get_by_id(ids["empty3"])["legacy_tax_id"], 15)

        # Empty Tax filter table & count updated automatically
        self.assertEqual(page._empty_tax_btn.text(), "Empty Tax Items (1)")
        self.assertEqual(page._table.rowCount(), 1)
        self.assertEqual(page._table.item(0, 1).text(), "TOLEX-DMR")
        self.assertEqual(page._selected_count_lbl.text(), "0 selected")

    def test_23_day_and_night_refresh_theme_updates_new_controls(self):
        from ui import theme as live_theme

        self._seed_ui_items()
        page = self._make_page()

        # Switch to dark mode without rebuilding page
        live_theme.theme_manager.set_mode("dark", notify=False)
        dark_p = live_theme.palette()
        page.refresh_theme(dark_p)
        self.app.processEvents()

        self.assertIn(dark_p["bg"], page.styleSheet())
        self.assertIn(dark_p["surface"], page._bulk_bar.styleSheet())
        self.assertIn(dark_p["bg"], page._empty_tax_btn.styleSheet())
        self.assertIn(dark_p["accent"], page._empty_tax_btn.styleSheet())
        self.assertIn(dark_p["bg"], page._bulk_tax_combo.styleSheet())
        self.assertIn(dark_p["accent"], page._assign_tax_btn.styleSheet())
        self.assertIn(dark_p["bg"], page._table.styleSheet())

        # Switch back to light mode
        live_theme.theme_manager.set_mode("light", notify=False)
        light_p = live_theme.palette()
        page.refresh_theme(light_p)
        self.app.processEvents()

        self.assertIn(light_p["bg"], page.styleSheet())
        self.assertIn(light_p["surface"], page._bulk_bar.styleSheet())
        self.assertIn(light_p["accent"], page._assign_tax_btn.styleSheet())
        self.assertNotIn(dark_p["surface"], page._bulk_bar.styleSheet())


if __name__ == "__main__":
    unittest.main(verbosity=2)
