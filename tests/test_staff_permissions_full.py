"""Comprehensive tests for Problem 3: granular staff permissions system.

Every test runs against a disposable temporary SQLite database via PHARMACY_DB.
Production ``data/pharmacy.db`` is never opened, read, or modified.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from database import auth
from database import backup_restore
from database.connection import get_connection, init_database
from database.account_roles import ensure_system_ledgers
from database.financial_year import ensure_default_financial_year
from database.account_group_dao import AccountGroupDAO
from database.credit_note_dao import CreditNoteDAO
from database.customer_receipt_dao import CustomerReceiptDAO
from database.debit_note_dao import DebitNoteDAO
from database.journal_dao import JournalDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.supplier_payment_dao import SupplierPaymentDAO


EXPECTED_TICK_LABELS = [
    "Sale Entry",
    "Purchase Entry",
    "Stock Adjustment",
    "Account Vouchers",
    "Reports",
    "Masters",
    "Backup",
    "Delete",
]


class StaffPermissionsFullTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="pms_staff_perms_")
        cls.db_path = os.path.join(cls._tmpdir.name, "test_staff_perms.db")
        os.environ["PHARMACY_DB"] = cls.db_path
        init_database()
        auth.ensure_auth_schema()
        ensure_default_financial_year()
        ensure_system_ledgers()
        cls._app = QApplication.instance() or QApplication([])
        cls._dialogs: list[tuple[str, str]] = []
        cls._originals = {}
        for name in ("warning", "information", "critical", "question"):
            cls._originals[name] = getattr(QMessageBox, name)
            setattr(QMessageBox, name, cls._record_dialog)

    @classmethod
    def _record_dialog(cls, parent, title, text, *args, **kwargs):
        cls._dialogs.append((str(title), str(text)))
        return QMessageBox.No

    @classmethod
    def tearDownClass(cls):
        auth.session.logout()
        for name, original in cls._originals.items():
            setattr(QMessageBox, name, original)
        cls._tmpdir.cleanup()

    def setUp(self):
        self.__class__._dialogs.clear()
        auth.session.logout()
        conn = get_connection()
        conn.execute("DELETE FROM auth_audit_log")
        conn.execute("DELETE FROM app_user_permissions")
        conn.execute("DELETE FROM app_users")
        conn.commit()
        conn.close()

        self.admin = auth.create_first_admin("owner", "OwnerPass#2026")
        self.sale_purchase_staff = auth.create_user(
            self.admin,
            "counter_staff",
            "StaffPass#2026",
            auth.ROLE_PHARMACIST_STAFF,
            permissions=["sale_entry", "purchase_entry"],
        )
        self.masters_staff = auth.create_user(
            self.admin,
            "masters_staff",
            "MastersPass#2026",
            auth.ROLE_PHARMACIST_STAFF,
            permissions=["masters"],
        )
        self.backup_staff = auth.create_user(
            self.admin,
            "backup_staff",
            "BackupPass#2026",
            auth.ROLE_PHARMACIST_STAFF,
            permissions=["backup"],
        )

    def tearDown(self):
        auth.session.logout()

    # ── Password hashing ──────────────────────────────────────────────

    def test_password_is_hashed_with_pbkdf2_salt_in_db(self):
        raw_conn = sqlite3.connect(self.db_path)
        try:
            row = raw_conn.execute(
                "SELECT password_hash FROM app_users WHERE username = ?",
                ("counter_staff",),
            ).fetchone()
        finally:
            raw_conn.close()
        self.assertIsNotNone(row)
        stored = row[0]
        self.assertNotEqual(stored, "StaffPass#2026")
        self.assertNotIn("StaffPass#2026", stored)
        scheme, iterations, salt_hex, digest_hex = stored.split("$", 3)
        self.assertEqual(scheme, "pbkdf2_sha256")
        self.assertGreaterEqual(int(iterations), 240_000)
        self.assertEqual(len(bytes.fromhex(salt_hex)), 16)
        self.assertEqual(len(bytes.fromhex(digest_hex)), 32)
        self.assertTrue(auth.verify_password("StaffPass#2026", stored))
        self.assertFalse(auth.verify_password("wrong-password", stored))

    def test_create_user_dialog_exposes_all_eight_permission_ticks(self):
        from screens.user_management import _CreateUserDialog

        dlg = _CreateUserDialog()
        labels = [cb.text() for cb in dlg.permission_grid.checkboxes.values()]
        self.assertEqual(labels, EXPECTED_TICK_LABELS)
        # Default role is staff with editable checkboxes
        self.assertEqual(dlg.role.currentText(), auth.ROLE_PHARMACIST_STAFF)
        for cb in dlg.permission_grid.checkboxes.values():
            self.assertTrue(cb.isEnabled())
        # Switching to ADMIN checks and locks all permissions
        dlg.role.setCurrentText(auth.ROLE_ADMIN)
        for cb in dlg.permission_grid.checkboxes.values():
            self.assertTrue(cb.isChecked())
            self.assertFalse(cb.isEnabled())

    # ── Staff with Sale Entry + Purchase Entry ONLY ───────────────────

    def test_sale_purchase_staff_menu_visibility_and_navigation_guards(self):
        from ui.main_window import PharmacyMainWindow

        self.assertTrue(auth.session.login("counter_staff", "StaffPass#2026"))
        win = PharmacyMainWindow(initialize_database=False)
        try:
            QApplication.processEvents()
            nav = win._nav

            # Top-level menus (use not isHidden() since headless windows aren't shown)
            self.assertFalse(nav._top_nav_buttons["Sales"].isHidden())
            self.assertFalse(nav._top_nav_buttons["Purchase"].isHidden())
            self.assertTrue(nav._top_nav_buttons["Account"].isHidden())
            self.assertTrue(nav._top_nav_buttons["Reports"].isHidden())
            self.assertTrue(nav._top_nav_buttons["Master"].isHidden())
            self.assertTrue(nav._top_nav_buttons["Schedule"].isHidden())

            # Purchase submenu: New Purchase visible, Stock Adjustment hidden
            purchase_actions = {
                a.text(): a for a in nav._top_nav_menus["Purchase"].actions()
                if not a.isSeparator()
            }
            self.assertTrue(purchase_actions["New Purchase"].isVisible())
            self.assertTrue(purchase_actions["New Purchase"].isEnabled())
            self.assertFalse(purchase_actions["Stock Adjustment"].isVisible())
            self.assertFalse(purchase_actions["Stock Adjustment"].isEnabled())

            # Can navigate to Counter Sale & New Purchase
            win._on_menu_action("Sales", "New Bill")
            cs_page = win._stack.currentWidget()
            self.assertTrue(win._is_route_current("Sales:New Bill"))

            # Footer shortcuts hide unticked sections
            shortcuts_text = cs_page._shortcuts_label.text()
            self.assertIn("Counter Sales: [Ctrl+S]", shortcuts_text)
            self.assertIn("Pur. Invoice: [Ctrl+I]", shortcuts_text)
            self.assertNotIn("Adjust: [Ctrl+A]", shortcuts_text)
            self.assertNotIn("Challan: [Ctrl+H]", shortcuts_text)
            self.assertNotIn("Supp. Payment: [Ctrl+P]", shortcuts_text)
            self.assertNotIn("Cust. Receipt: [Ctrl+R]", shortcuts_text)

            # Header quick-action buttons hidden for forbidden sections
            self.assertTrue(cs_page._btn_stock_adjustment.isHidden())
            self.assertTrue(cs_page._btn_supplier_balance.isHidden())
            self.assertTrue(cs_page._btn_customer_balance.isHidden())
            self.assertFalse(cs_page._hist_new_purchase_btn.isHidden())

            # Bill Delete button disabled
            self.assertFalse(cs_page._bill_delete_btn.isEnabled())

            # Can navigate to Purchase Entry
            win._on_menu_action("Purchase", "New Purchase")
            self.assertTrue(win._is_route_current("Purchase:New Purchase"))

            # Forbidden routes are strictly blocked
            forbidden_routes = [
                ("Purchase", "Stock Adjustment"),
                ("Account", "Supplier Payment Voucher"),
                ("Account", "Customer Receipt Voucher"),
                ("Account", "Journal Entry"),
                ("Reports", "GST Report"),
                ("Reports", "Daily Itemwise Sales"),
                ("Master", "Item Master"),
                ("Master", "Backup & Restore"),
                ("Master", "User Master"),
                ("Master", "Financial Year"),
            ]
            for menu, action in forbidden_routes:
                self.__class__._dialogs.clear()
                win._on_menu_action(menu, action)
                self.assertTrue(
                    win._is_route_current("Purchase:New Purchase"),
                    f"Forbidden route {menu}:{action} unexpectedly navigated",
                )
                self.assertTrue(
                    any(t == "Permission denied" for t, _ in self.__class__._dialogs),
                    f"Expected Permission denied dialog for {menu}:{action}",
                )

            # Forbidden Ctrl shortcuts are blocked
            for qt_key in (Qt.Key_A, Qt.Key_P, Qt.Key_R, Qt.Key_G, Qt.Key_T):
                self.__class__._dialogs.clear()
                ev = QKeyEvent(QEvent.KeyPress, qt_key, Qt.ControlModifier)
                handled = win._shortcut_filter.eventFilter(win, ev)
                self.assertTrue(handled)
                self.assertTrue(
                    win._is_route_current("Purchase:New Purchase"),
                    f"Ctrl+{chr(qt_key)} unexpectedly navigated",
                )

            # Direct CounterSalePage handlers for Challan & Stock Adjustment blocked
            self.__class__._dialogs.clear()
            cs_page._open_challan()
            self.assertTrue(any(t == "Permission denied" for t, _ in self.__class__._dialogs))
            self.__class__._dialogs.clear()
            cs_page._open_stock_adjustment()
            self.assertTrue(any(t == "Permission denied" for t, _ in self.__class__._dialogs))
            self.__class__._dialogs.clear()
            cs_page._on_ctrl_a_pressed()
            self.assertTrue(any(t == "Permission denied" for t, _ in self.__class__._dialogs))
        finally:
            win.close()

    def test_sale_billing_works_for_sale_purchase_staff(self):
        """Staff with Sale Entry + Purchase Entry can save a real sale invoice."""
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO companies (company_name, short_name) VALUES ('PermTestCo', 'PTC')"
            )
            comp_id = conn.execute(
                "SELECT id FROM companies WHERE company_name='PermTestCo'"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO items (item_name, company_id, tax_structure, pack_size) VALUES ('PermTab 500', ?, '12%', '10')",
                (comp_id,),
            )
            item_id = conn.execute(
                "SELECT id FROM items WHERE item_name='PermTab 500'"
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO stock_batches
                   (item_id, batch_no, expiry, mrp, purchase_rate, stock_qty, pack_size)
                   VALUES (?, 'B1', '2029-12', 100.0, 60.0, 50, '10')""",
                (item_id,),
            )
            batch_id = conn.execute(
                "SELECT id FROM stock_batches WHERE item_id=? AND batch_no='B1'",
                (item_id,),
            ).fetchone()[0]
            conn.commit()
        finally:
            conn.close()

        self.assertTrue(auth.session.login("counter_staff", "StaffPass#2026"))
        self.assertTrue(auth.session.has_permission(auth.PERM_COUNTER_SALE))
        self.assertTrue(auth.session.has_permission(auth.PERM_PURCHASE))
        self.assertFalse(auth.session.has_permission(auth.PERM_DELETE_TRANSACTIONS))

        inv_id = SalesDAO.insert_invoice(
            bill_no=None,
            sale_date=date.today().isoformat(),
            sale_time="10:00",
            sale_type="Cash",
            customer_id=None,
            patient_name="Walk In Patient",
            doctor_id=None,
            discount=0.0,
            paid_amount=20.0,
            total_amount=20.0,
            round_off=0.0,
            net_amount=20.0,
            remarks="",
            items=[
                {
                    "item_id": item_id,
                    "stock_batch_id": batch_id,
                    "pack_size": "10",
                    "location": "",
                    "batch_no": "B1",
                    "expiry": "2029-12",
                    "mrp": 100.0,
                    "sale_qty": 2,
                    "discount_amount": 0.0,
                    "amount": 20.0,
                }
            ],
        )
        self.assertGreater(inv_id, 0)
        # Cannot delete that invoice without Delete permission
        with self.assertRaises(auth.PermissionDenied):
            SalesDAO.delete_invoice(inv_id)
        # Cleanup via admin so other tests see clean state
        auth.session.logout()
        auth.session.login("owner", "OwnerPass#2026")
        SalesDAO.delete_invoice(inv_id)
        self.assertIsNone(SalesDAO.get_by_id(inv_id))

    def test_delete_buttons_disabled_and_daos_blocked_without_delete_perm(self):
        from screens.account_group_master import AccountGroupMasterPage
        from screens.counter_sale import CounterSalePage
        from screens.credit_note import CreditNotePage
        from screens.customer_receipt import CustomerReceiptPage
        from screens.debit_note import DebitNotePage
        from screens.journal_entry import JournalEntryPage
        from screens.purchase_invoice import PurchaseInvoicePage
        from screens.supplier_payment import SupplierPaymentPage

        self.assertTrue(auth.session.login("counter_staff", "StaffPass#2026"))
        self.assertFalse(auth.session.can_delete())
        self.assertFalse(auth.session.can_backup())

        pages = [
            (CounterSalePage(), "_bill_delete_btn"),
            (PurchaseInvoicePage(), "_delete_btn"),
            (DebitNotePage(), "_delete_btn"),
            (CreditNotePage(), "_delete_btn"),
            (CustomerReceiptPage(), "_delete_btn"),
            (SupplierPaymentPage(), "_delete_btn"),
            (JournalEntryPage(), "_delete_btn"),
            (AccountGroupMasterPage(), "_delete_btn"),
        ]
        for page, attr in pages:
            btn = getattr(page, attr, None)
            self.assertIsNotNone(btn, f"{page.__class__.__name__} missing {attr}")
            self.assertFalse(btn.isEnabled(), f"{page.__class__.__name__}.{attr} should be disabled")
            self.__class__._dialogs.clear()
            page._on_delete()
            self.assertTrue(
                any(t == "Permission denied" for t, _ in self.__class__._dialogs),
                f"{page.__class__.__name__}._on_delete did not deny",
            )
            page.close()

        # Backend DAOs block deletion when Delete permission is OFF
        for fn, args in (
            (SalesDAO.delete_invoice, (999999,)),
            (PurchaseDAO.delete_invoice, (999999,)),
            (DebitNoteDAO.delete_debit_note, (999999,)),
            (CreditNoteDAO.delete_credit_note, (999999,)),
            (CustomerReceiptDAO.delete_receipt, (999999,)),
            (SupplierPaymentDAO.delete_payment, (999999,)),
            (JournalDAO.delete_entry, (999999,)),
            (AccountGroupDAO.delete, (999999,)),
        ):
            with self.assertRaises(auth.PermissionDenied):
                fn(*args)

        # Backup & Restore service blocked
        out_path = os.path.join(self._tmpdir.name, "should_not_exist.db")
        with self.assertRaises(auth.PermissionDenied):
            backup_restore.create_backup(out_path)
        self.assertFalse(os.path.exists(out_path))
        with self.assertRaises(auth.PermissionDenied):
            backup_restore.restore_backup(out_path)

    # ── Staff with Masters ticked cannot open User Master ─────────────

    def test_masters_staff_cannot_open_user_management_or_change_perms(self):
        from screens.user_management import UserManagementPage
        from ui.main_window import PharmacyMainWindow

        self.assertTrue(auth.session.login("masters_staff", "MastersPass#2026"))
        win = PharmacyMainWindow(initialize_database=False)
        try:
            QApplication.processEvents()
            self.assertFalse(win._nav._top_nav_buttons["Master"].isHidden())
            master_actions = {
                a.text(): a for a in win._nav._top_nav_menus["Master"].actions()
                if not a.isSeparator()
            }
            self.assertTrue(master_actions["Item Master"].isVisible())
            self.assertFalse(master_actions["User Master"].isVisible())
            self.assertFalse(master_actions["Backup & Restore"].isVisible())
            self.assertFalse(master_actions["Financial Year"].isVisible())
            self.assertFalse(master_actions["Import Data"].isVisible())
            self.assertFalse(master_actions["Category Master"].isVisible())

            # Direct navigation to User Master blocked
            self.__class__._dialogs.clear()
            win._on_menu_action("Master", "User Master")
            self.assertTrue(any(t == "Permission denied" for t, _ in self.__class__._dialogs))

            # Direct widget guard & service call blocked
            um_page = UserManagementPage()
            self.assertFalse(um_page._guard())
            with self.assertRaises(auth.PermissionDenied):
                auth.set_user_permissions(
                    auth.session.user,
                    self.sale_purchase_staff["id"],
                    ["delete"],
                )
        finally:
            win.close()

    # ── Staff with Backup ticked ONLY ─────────────────────────────────

    def test_backup_staff_can_backup_only_not_restore(self):
        from ui.main_window import PharmacyMainWindow

        self.assertTrue(auth.session.login("backup_staff", "BackupPass#2026"))
        win = PharmacyMainWindow(initialize_database=False)
        try:
            QApplication.processEvents()
            self.assertFalse(win._nav._top_nav_buttons["Master"].isHidden())
            master_actions = {
                a.text(): a for a in win._nav._top_nav_menus["Master"].actions()
                if not a.isSeparator()
            }
            self.assertTrue(master_actions["Backup & Restore"].isVisible())
            self.assertFalse(master_actions["Item Master"].isVisible())
            self.assertFalse(master_actions["User Master"].isVisible())

            win._on_menu_action("Master", "Backup & Restore")
            page = win._stack.currentWidget()
            self.assertTrue(page._create_btn.isEnabled())
            self.assertFalse(page._restore_btn.isEnabled())
            with self.assertRaises(auth.PermissionDenied):
                backup_restore.restore_backup(self.db_path)
        finally:
            win.close()

    # ── Admin has full access ─────────────────────────────────────────

    def test_admin_has_full_access_including_user_master_delete_backup(self):
        from ui.main_window import PharmacyMainWindow

        self.assertTrue(auth.session.login("owner", "OwnerPass#2026"))
        self.assertTrue(auth.session.is_admin())
        self.assertTrue(auth.session.can_delete())
        self.assertTrue(auth.session.can_backup())

        win = PharmacyMainWindow(initialize_database=False)
        try:
            QApplication.processEvents()
            for menu in ("Sales", "Purchase", "Account", "Reports", "Master", "Schedule"):
                self.assertFalse(win._nav._top_nav_buttons[menu].isHidden(), menu)

            win._on_menu_action("Sales", "New Bill")
            cs_page = win._stack.currentWidget()
            self.assertTrue(cs_page._bill_delete_btn.isEnabled())
            self.assertIn("Adjust: [Ctrl+A]", cs_page._shortcuts_label.text())
            self.assertIn("Supp. Payment: [Ctrl+P]", cs_page._shortcuts_label.text())

            win._on_menu_action("Master", "User Master")
            self.assertTrue(win._is_route_current("Master:User Master"))

            win._on_menu_action("Master", "Backup & Restore")
            br_page = win._stack.currentWidget()
            self.assertTrue(br_page._create_btn.isEnabled())
            self.assertTrue(br_page._restore_btn.isEnabled())

            # Admin can update staff permissions
            auth.set_user_permissions(
                auth.session.user,
                self.sale_purchase_staff["id"],
                ["sale_entry", "delete"],
            )
            self.assertTrue(
                auth.has_permission(
                    auth.get_user("counter_staff"),
                    auth.PERM_DELETE_TRANSACTIONS,
                )
            )
            self.assertFalse(
                auth.has_permission(
                    auth.get_user("counter_staff"),
                    auth.PERM_PURCHASE,
                )
            )
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
