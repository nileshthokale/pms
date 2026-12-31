"""FIX #12 tests — normalized duplicate name checks for Customer, Supplier, Item masters.

Verifies:
1. ``normalize_master_name`` trims outer spaces, collapses internal whitespace runs,
   and uppercases.
2. CustomerDAO blocks normalized duplicates (case / extra spaces / tabs) on both
   ``insert()`` and ``update()`` with ``ValueError`` naming the existing record.
3. SupplierDAO blocks normalized duplicates on both ``insert()`` and ``update()``
   with ``ValueError`` naming the existing record.
4. ItemDAO preserves unit-scoped uniqueness ``(normalized item_name, unit_id)``:
   - same normalized name + same unit (including NULL unit) blocked with ``ValueError``
     showing existing item name;
   - same normalized name + different unit allowed.
5. Distinct names are allowed on create and edit; self-edits are allowed.
6. Pre-seeded legacy duplicate rows remain completely untouched in the DB, and
   non-name edits to an existing duplicate row stay allowed.
7. Master dialogs (``_CustomerDialog``, ``_SupplierDialog``, ``_ItemDialog``)
   show a warning dialog containing the existing record name and refuse to save.
8. Running against a temp copy of the pre-fix backup DB leaves all existing rows intact.

All tests use disposable temporary SQLite databases. ``data/pharmacy.db`` is never used.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HAS_PYSIDE6 = False
try:
    from PySide6.QtWidgets import QApplication, QMessageBox

    HAS_PYSIDE6 = True
except ImportError:  # pragma: no cover - environment dependent
    pass

ROOT = Path(__file__).resolve().parent.parent
BACKUP_DB = (
    Path(r"C:\Users\Nilesh\OneDrive\Desktop\Pharmacy Management System\backups")
    / "pharmacy_pre_fix4_20261231_113912.db"
)


def _fresh_db(tag: str) -> str:
    db_path = os.path.join(tempfile.gettempdir(), f"pharmacy_fix12_{tag}_{os.getpid()}.db")
    for suffix in ("", "-wal", "-shm"):
        stale = db_path + suffix
        if os.path.exists(stale):
            os.remove(stale)
    os.environ["PHARMACY_DB"] = db_path
    os.environ["PHARMACY_TEST_PROTECTED_DB"] = os.path.join(
        tempfile.gettempdir(), f"pharmacy_fix12_protected_{os.getpid()}.db"
    )
    return db_path


class NormalizeHelperTests(unittest.TestCase):
    def test_normalize_master_name_variants(self):
        from database.name_normalize import normalize_master_name

        self.assertEqual(
            normalize_master_name("SHREE RAM MEDICAL"), "SHREE RAM MEDICAL"
        )
        self.assertEqual(
            normalize_master_name("shree ram medical"), "SHREE RAM MEDICAL"
        )
        self.assertEqual(
            normalize_master_name("  SHREE   RAM\t\tMEDICAL  "), "SHREE RAM MEDICAL"
        )
        self.assertEqual(normalize_master_name(None), "")
        self.assertEqual(normalize_master_name("   "), "")


class _FreshDBBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_path = _fresh_db(cls.__name__)
        from database.connection import init_database

        init_database()

    @classmethod
    def tearDownClass(cls):
        for suffix in ("", "-wal", "-shm"):
            p = cls.db_path + suffix
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def setUp(self):
        from database.connection import get_connection

        os.environ["PHARMACY_DB"] = self.db_path
        conn = get_connection()
        for table in (
            "item_ingredients",
            "items",
            "units",
            "customers",
            "suppliers",
            "account_ledgers",
        ):
            conn.execute(f'DELETE FROM "{table}"')
        conn.commit()
        conn.close()


class CustomerDuplicateTests(_FreshDBBase):
    def test_insert_and_update_block_normalized_duplicates(self):
        from database.customer_dao import CustomerDAO

        c1 = CustomerDAO.insert("SHREE RAM MEDICAL", city="Pune")
        self.assertTrue(CustomerDAO.name_exists("shree ram medical"))
        self.assertTrue(CustomerDAO.name_exists("  SHREE  RAM  MEDICAL  "))
        self.assertFalse(CustomerDAO.name_exists("SHREE RAM MEDICAL", exclude_id=c1))

        for variant in ("shree ram medical", "SHREE  RAM  MEDICAL", "  Shree\tRam  Medical "):
            with self.assertRaises(ValueError) as ctx:
                CustomerDAO.insert(variant)
            self.assertIn("SHREE RAM MEDICAL", str(ctx.exception))

        # Distinct name allowed
        c2 = CustomerDAO.insert("GANESH PHARMA", city="Nashik")
        self.assertNotEqual(c1, c2)

        # Self edit allowed (even changing case/spacing or other fields)
        CustomerDAO.update(c1, "SHREE RAM MEDICAL", city="Mumbai")
        self.assertEqual(CustomerDAO.get_by_id(c1)["city"], "Mumbai")
        CustomerDAO.update(c1, "shree  ram  medical", city="Satara")
        self.assertEqual(CustomerDAO.get_by_id(c1)["city"], "Satara")

        # Edit c2 to conflict with c1 blocked and leaves c2 intact
        with self.assertRaises(ValueError) as ctx:
            CustomerDAO.update(c2, "  Shree   Ram   Medical ")
        self.assertIn("shree  ram  medical", str(ctx.exception))
        self.assertEqual(CustomerDAO.get_by_id(c2)["customer_name"], "GANESH PHARMA")

        # Still only 2 customers
        self.assertEqual(len(CustomerDAO.get_all()), 2)

    def test_preseeded_duplicates_stay_untouched(self):
        from database.connection import get_connection
        from database.customer_dao import CustomerDAO

        conn = get_connection()
        conn.execute(
            "INSERT INTO customers (id, customer_name, contact_no) VALUES (10, 'SHREE RAM MEDICAL', '1111111111')"
        )
        conn.execute(
            "INSERT INTO customers (id, customer_name, contact_no) VALUES (11, 'shree  ram  medical', '2222222222')"
        )
        conn.commit()
        conn.close()

        # Creating a third normalized duplicate is blocked
        with self.assertRaises(ValueError) as ctx:
            CustomerDAO.insert("Shree Ram Medical")
        self.assertIn("SHREE RAM MEDICAL", str(ctx.exception))

        # Both pre-seeded rows remain intact
        self.assertEqual(len(CustomerDAO.get_all()), 2)
        self.assertEqual(CustomerDAO.get_by_id(10)["customer_name"], "SHREE RAM MEDICAL")
        self.assertEqual(CustomerDAO.get_by_id(11)["customer_name"], "shree  ram  medical")

        # Editing non-name fields on a pre-seeded duplicate is allowed
        CustomerDAO.update(11, "shree  ram  medical", contact_no="3333333333")
        self.assertEqual(CustomerDAO.get_by_id(11)["contact_no"], "3333333333")
        self.assertEqual(len(CustomerDAO.get_all()), 2)


class SupplierDuplicateTests(_FreshDBBase):
    def test_insert_and_update_block_normalized_duplicates(self):
        from database.supplier_dao import SupplierDAO

        s1 = SupplierDAO.insert("SHREE RAM MEDICAL", city="Pune")
        self.assertTrue(SupplierDAO.name_exists("shree ram medical"))
        self.assertTrue(SupplierDAO.name_exists("SHREE  RAM  MEDICAL"))
        self.assertFalse(SupplierDAO.name_exists("SHREE RAM MEDICAL", exclude_id=s1))

        for variant in ("shree ram medical", "SHREE  RAM  MEDICAL", "  shree\tram  medical "):
            with self.assertRaises(ValueError) as ctx:
                SupplierDAO.insert(variant)
            self.assertIn("SHREE RAM MEDICAL", str(ctx.exception))

        # Distinct name allowed
        s2 = SupplierDAO.insert("APEX DISTRIBUTORS", city="Pune")
        self.assertNotEqual(s1, s2)

        # Self edit allowed
        SupplierDAO.update(s1, "SHREE RAM MEDICAL", city="Mumbai")
        self.assertEqual(SupplierDAO.get_by_id(s1)["city"], "Mumbai")

        # Edit s2 to conflict with s1 blocked
        with self.assertRaises(ValueError) as ctx:
            SupplierDAO.update(s2, "shree  ram  medical")
        self.assertIn("SHREE RAM MEDICAL", str(ctx.exception))
        self.assertEqual(SupplierDAO.get_by_id(s2)["supplier_name"], "APEX DISTRIBUTORS")
        self.assertEqual(len(SupplierDAO.get_all()), 2)

    def test_preseeded_duplicates_stay_untouched(self):
        from database.connection import get_connection
        from database.supplier_dao import SupplierDAO

        conn = get_connection()
        conn.execute(
            "INSERT INTO suppliers (id, supplier_name, contact_no) VALUES (20, 'SHREE RAM MEDICAL', '1111111111')"
        )
        conn.execute(
            "INSERT INTO suppliers (id, supplier_name, contact_no) VALUES (21, 'shree  ram  medical', '2222222222')"
        )
        conn.commit()
        conn.close()

        with self.assertRaises(ValueError) as ctx:
            SupplierDAO.insert("Shree Ram Medical")
        self.assertIn("SHREE RAM MEDICAL", str(ctx.exception))

        self.assertEqual(len(SupplierDAO.get_all()), 2)
        SupplierDAO.update(21, "shree  ram  medical", contact_no="4444444444")
        self.assertEqual(SupplierDAO.get_by_id(21)["contact_no"], "4444444444")
        self.assertEqual(len(SupplierDAO.get_all()), 2)


class ItemDuplicateTests(_FreshDBBase):
    def _unit(self, name: str) -> int:
        from database.unit_dao import UnitDAO

        return UnitDAO.insert(name)

    def test_insert_and_update_unit_scoped_normalized_duplicates(self):
        from database.item_dao import ItemDAO

        tablet = self._unit("TABLET")
        gel = self._unit("GEL")

        i1 = ItemDAO.insert("SHREE RAM MEDICAL", unit_id=tablet, mrp=10.0)
        self.assertTrue(ItemDAO.name_exists("shree ram medical", tablet))
        self.assertTrue(ItemDAO.name_exists("SHREE  RAM  MEDICAL", tablet))
        self.assertFalse(ItemDAO.name_exists("shree ram medical", gel))
        self.assertFalse(ItemDAO.name_exists("SHREE RAM MEDICAL", tablet, exclude_id=i1))

        # Same normalized name + same unit blocked with ValueError showing existing name
        for variant in ("SHREE RAM MEDICAL", "shree ram medical", "  SHREE  RAM  MEDICAL  "):
            with self.assertRaises(ValueError) as ctx:
                ItemDAO.insert(variant, unit_id=tablet)
            self.assertIn("SHREE RAM MEDICAL", str(ctx.exception))

        # Same normalized name + DIFFERENT unit allowed
        i_gel = ItemDAO.insert("shree  ram  medical", unit_id=gel)
        self.assertNotEqual(i1, i_gel)

        # Distinct name + same unit allowed
        i_other = ItemDAO.insert("DOLO 650", unit_id=tablet)

        # Self edit allowed
        ItemDAO.update(i1, "SHREE RAM MEDICAL", unit_id=tablet, mrp=15.0)
        self.assertEqual(ItemDAO.get_by_id(i1)["mrp"], 15.0)

        # Edit i_other to conflict with i1 (same unit) blocked
        with self.assertRaises(ValueError) as ctx:
            ItemDAO.update(i_other, "shree  ram  medical", unit_id=tablet)
        self.assertIn("SHREE RAM MEDICAL", str(ctx.exception))
        self.assertEqual(ItemDAO.get_by_id(i_other)["item_name"], "DOLO 650")

        # Edit i_other to conflict with i_gel by changing unit also blocked
        with self.assertRaises(ValueError) as ctx:
            ItemDAO.update(i_other, "SHREE RAM MEDICAL", unit_id=gel)
        self.assertIn("shree  ram  medical", str(ctx.exception))

        # NULL unit normalized duplicate blocked
        i_null = ItemDAO.insert("NULL UNIT ITEM", unit_id=None)
        with self.assertRaises(ValueError) as ctx:
            ItemDAO.insert("  null   unit  item ", unit_id=None)
        self.assertIn("NULL UNIT ITEM", str(ctx.exception))
        self.assertIsNotNone(ItemDAO.get_by_id(i_null))

    def test_preseeded_item_duplicates_stay_untouched(self):
        from database.connection import get_connection
        from database.item_dao import ItemDAO

        tablet = self._unit("TABLET")
        conn = get_connection()
        conn.execute(
            "INSERT INTO items (id, item_name, unit_id, mrp) VALUES (30, 'SHREE RAM MEDICAL', ?, 10.0)",
            (tablet,),
        )
        conn.execute(
            "INSERT INTO items (id, item_name, unit_id, mrp) VALUES (31, 'shree  ram  medical', ?, 20.0)",
            (tablet,),
        )
        conn.commit()
        conn.close()

        with self.assertRaises(ValueError) as ctx:
            ItemDAO.insert("Shree Ram Medical", unit_id=tablet)
        self.assertIn("SHREE RAM MEDICAL", str(ctx.exception))

        self.assertEqual(len(ItemDAO.get_all()), 2)
        ItemDAO.update(31, "shree  ram  medical", unit_id=tablet, mrp=25.0)
        self.assertEqual(ItemDAO.get_by_id(31)["mrp"], 25.0)
        self.assertEqual(len(ItemDAO.get_all()), 2)


@unittest.skipUnless(HAS_PYSIDE6, "PySide6 not available")
class MasterDialogDuplicateWarningTests(_FreshDBBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.app = QApplication.instance() or QApplication([])

    def _capture_warnings(self):
        patcher = mock.patch.object(QMessageBox, "warning")
        mock_warn = patcher.start()
        self.addCleanup(patcher.stop)
        return mock_warn

    def test_customer_dialog_shows_existing_name(self):
        from database.customer_dao import CustomerDAO
        from screens.customer_master import _CustomerDialog

        mock_warn = self._capture_warnings()
        CustomerDAO.insert("SHREE RAM MEDICAL")
        other_id = CustomerDAO.insert("OTHER CUSTOMER")

        # Create duplicate
        dlg = _CustomerDialog()
        self.addCleanup(dlg.deleteLater)
        dlg._customer_name_edit.setText("shree  ram  medical")
        dlg._on_save()
        self.assertFalse(dlg.was_saved)
        mock_warn.assert_called_once()
        self.assertIn("SHREE RAM MEDICAL", mock_warn.call_args[0][2])

        # Edit duplicate
        mock_warn.reset_mock()
        dlg_edit = _CustomerDialog(customer=CustomerDAO.get_by_id(other_id))
        self.addCleanup(dlg_edit.deleteLater)
        dlg_edit._customer_name_edit.setText("Shree Ram Medical")
        dlg_edit._on_save()
        self.assertFalse(dlg_edit.was_saved)
        mock_warn.assert_called_once()
        self.assertIn("SHREE RAM MEDICAL", mock_warn.call_args[0][2])

    def test_supplier_dialog_shows_existing_name(self):
        from database.supplier_dao import SupplierDAO
        from screens.supplier_master import _SupplierDialog

        mock_warn = self._capture_warnings()
        SupplierDAO.insert("SHREE RAM MEDICAL")
        other_id = SupplierDAO.insert("OTHER SUPPLIER")

        dlg = _SupplierDialog()
        self.addCleanup(dlg.deleteLater)
        dlg._supplier_name_edit.setText("shree  ram  medical")
        dlg._on_save()
        self.assertFalse(dlg.was_saved)
        mock_warn.assert_called_once()
        self.assertIn("SHREE RAM MEDICAL", mock_warn.call_args[0][2])

        mock_warn.reset_mock()
        dlg_edit = _SupplierDialog(supplier=SupplierDAO.get_by_id(other_id))
        self.addCleanup(dlg_edit.deleteLater)
        dlg_edit._supplier_name_edit.setText("Shree Ram Medical")
        dlg_edit._on_save()
        self.assertFalse(dlg_edit.was_saved)
        mock_warn.assert_called_once()
        self.assertIn("SHREE RAM MEDICAL", mock_warn.call_args[0][2])

    def test_item_dialog_shows_existing_name_same_unit_and_allows_other_unit(self):
        from database.item_dao import ItemDAO
        from database.unit_dao import UnitDAO
        from screens.item_master import _ItemDialog

        mock_warn = self._capture_warnings()
        tablet = UnitDAO.insert("TABLET")
        gel = UnitDAO.insert("GEL")
        ItemDAO.insert("SHREE RAM MEDICAL", unit_id=tablet)

        # Same normalized name + same unit rejected with existing name
        dlg = _ItemDialog()
        self.addCleanup(dlg.deleteLater)
        dlg._item_name_edit.setText("shree  ram  medical")
        dlg._unit_combo.setCurrentIndex(dlg._unit_combo.findData(tablet))
        dlg._on_save()
        self.assertFalse(dlg.was_saved)
        mock_warn.assert_called_once()
        self.assertIn("SHREE RAM MEDICAL", mock_warn.call_args[0][2])

        # Same normalized name + different unit allowed
        mock_warn.reset_mock()
        dlg_gel = _ItemDialog()
        self.addCleanup(dlg_gel.deleteLater)
        dlg_gel._item_name_edit.setText("shree  ram  medical")
        dlg_gel._unit_combo.setCurrentIndex(dlg_gel._unit_combo.findData(gel))
        dlg_gel._on_save()
        self.assertTrue(dlg_gel.was_saved)
        mock_warn.assert_not_called()


@unittest.skipUnless(BACKUP_DB.exists(), "Backup DB not found")
class BackupCopyIsolationTests(unittest.TestCase):
    def test_backup_copy_existing_rows_intact_and_dups_blocked(self):
        tmp_db = _fresh_db("backup_copy")
        shutil.copy2(BACKUP_DB, tmp_db)
        try:
            from database.connection import get_connection
            from database.customer_dao import CustomerDAO
            from database.supplier_dao import SupplierDAO
            from database.item_dao import ItemDAO

            conn = get_connection()
            cust_before = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
            sup_before = conn.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0]
            item_before = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            sample_cust = conn.execute("SELECT customer_name FROM customers ORDER BY id LIMIT 1").fetchone()[0]
            sample_sup = conn.execute("SELECT supplier_name FROM suppliers ORDER BY id LIMIT 1").fetchone()[0]
            sample_item = conn.execute("SELECT item_name, unit_id FROM items ORDER BY id LIMIT 1").fetchone()
            conn.close()

            with self.assertRaises(ValueError) as ctx:
                CustomerDAO.insert(f"  {sample_cust.lower().replace(' ', '  ')}  ")
            self.assertIn(sample_cust, str(ctx.exception))

            with self.assertRaises(ValueError) as ctx:
                SupplierDAO.insert(f"  {sample_sup.lower().replace(' ', '  ')}  ")
            self.assertIn(sample_sup, str(ctx.exception))

            with self.assertRaises(ValueError) as ctx:
                ItemDAO.insert(
                    f"  {sample_item[0].lower().replace(' ', '  ')}  ",
                    unit_id=sample_item[1],
                )
            self.assertIn(sample_item[0], str(ctx.exception))

            conn = get_connection()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], cust_before)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0], sup_before)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], item_before)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            conn.close()
        finally:
            for suffix in ("", "-wal", "-shm"):
                p = tmp_db + suffix
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
