"""FIX #4 (friendly Database Locked Retry dialog) + FIX #3 UI wiring tests.

Never touches production ``data/pharmacy.db``: all DB operations run against
isolated temp copies of ``backups/pharmacy_pre_fix4_20261231_113912.db`` (or a
fresh temp schema DB if the backup file is absent) with ``PHARMACY_DB`` and
``PHARMACY_TEST_PROTECTED_DB`` configured.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import date
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

_PROD_DB = os.path.join(REPO_ROOT, "data", "pharmacy.db")
os.environ.setdefault("PHARMACY_TEST_PROTECTED_DB", _PROD_DB)

_BACKUP_CANDIDATES = [
    os.path.join(REPO_ROOT, "backups", "pharmacy_pre_fix4_20261231_113912.db"),
    r"C:\Users\Nilesh\OneDrive\Desktop\Pharmacy Management System\backups\pharmacy_pre_fix4_20261231_113912.db",
]

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

_app = QApplication.instance() or QApplication([])

from database import auth, financial_year
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from ui.db_retry import (
    CONCURRENT_EDIT_MESSAGE,
    DB_LOCKED_MESSAGE,
    accepts_keyword_arg,
    call_with_db_lock_retry,
    is_concurrent_edit_error,
    is_db_locked_error,
)


def _find_backup_db() -> str | None:
    for path in _BACKUP_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def _start_exclusive_lock_holder(db_path: str) -> subprocess.Popen[str]:
    """Spawn a separate Python process holding ``BEGIN EXCLUSIVE`` on *db_path*."""
    script = textwrap.dedent(
        """
        import sqlite3, sys
        db_path = sys.argv[1]
        conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("BEGIN EXCLUSIVE")
        print("LOCKED", flush=True)
        for line in sys.stdin:
            if line.strip() == "RELEASE":
                conn.execute("ROLLBACK")
                conn.close()
                print("RELEASED", flush=True)
                break
        """
    )
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", script, db_path],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    ready = proc.stdout.readline().strip()
    if ready != "LOCKED":
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"Lock holder failed to acquire lock: {ready!r} {err!r}")
    return proc


def _release_lock_holder(proc: subprocess.Popen[str]) -> None:
    try:
        if proc.poll() is None:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.write("RELEASE\n")
                proc.stdin.flush()
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.readline()
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe and not pipe.closed:
                pipe.close()
        if proc.poll() is None:
            proc.wait(timeout=10)


class _DummyConcurrentEditError(RuntimeError):
    pass


_DummyConcurrentEditError.__name__ = "ConcurrentEditError"


class TestDbRetryHelpers(unittest.TestCase):
    def test_is_db_locked_error_classification(self):
        self.assertTrue(is_db_locked_error(sqlite3.OperationalError("database is locked")))
        self.assertTrue(is_db_locked_error(sqlite3.OperationalError("DATABASE TABLE IS LOCKED")))
        self.assertTrue(is_db_locked_error(sqlite3.OperationalError("SQLITE_BUSY: database busy")))
        self.assertFalse(is_db_locked_error(sqlite3.OperationalError("no such table: missing")))
        self.assertFalse(is_db_locked_error(RuntimeError("database is locked")))
        self.assertFalse(is_db_locked_error(None))

    def test_is_concurrent_edit_error_classification(self):
        self.assertTrue(is_concurrent_edit_error(_DummyConcurrentEditError("mismatch")))
        self.assertTrue(
            is_concurrent_edit_error(ValueError("Bill changed by another user, reopen bill"))
        )
        self.assertFalse(is_concurrent_edit_error(ValueError("some other error")))
        self.assertFalse(is_concurrent_edit_error(None))

    def test_accepts_keyword_arg(self):
        def f_plain(a, b=1):
            return a + b

        def f_kwonly(a, *, expected_version=None):
            return (a, expected_version)

        def f_varkw(a, **kwargs):
            return (a, kwargs)

        self.assertFalse(accepts_keyword_arg(f_plain, "expected_version"))
        self.assertTrue(accepts_keyword_arg(f_kwonly, "expected_version"))
        self.assertTrue(accepts_keyword_arg(f_varkw, "expected_version"))

    def test_non_lock_error_propagates_without_dialog(self):
        def boom():
            raise sqlite3.OperationalError("no such column: foo")

        with mock.patch("ui.db_retry.QMessageBox") as m_box:
            with self.assertRaises(sqlite3.OperationalError):
                call_with_db_lock_retry(None, boom, action_label="save")
            m_box.assert_not_called()


class TestRealCrossProcessDbLockRetry(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="pharmacy_fix4_")
        cls._db_path = os.path.join(cls._tmpdir, "test_copy.db")
        backup = _find_backup_db()
        if backup:
            shutil.copy2(backup, cls._db_path)
            cls._used_backup = backup
        else:
            cls._used_backup = None
        cls._prev_db = os.environ.get("PHARMACY_DB")
        cls._prev_safe = os.environ.get("PHARMACY_TEST_SAFE_DB")
        cls._prev_prot = os.environ.get("PHARMACY_TEST_PROTECTED_DB")
        os.environ["PHARMACY_DB"] = cls._db_path
        os.environ["PHARMACY_TEST_PROTECTED_DB"] = _PROD_DB
        os.environ["PHARMACY_TEST_SAFE_DB"] = cls._db_path

        init_database()
        auth.ensure_auth_schema()
        financial_year.ensure_financial_year_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        # Ensure we have an active admin session for save calls.
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM app_users WHERE role='ADMIN' AND is_active=1 LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        if row:
            auth.session.user = dict(row)
        else:
            auth.session.login("admin", "admin-pass-1")

        # Grab a valid customer + sellable batch from the backup copy.
        cls._customer_id = CustomerDAO.get_or_create_walkin()
        conn = get_connection()
        try:
            it = conn.execute(
                """
                SELECT id AS item_id, item_name
                FROM items
                WHERE COALESCE(is_active, 1) = 1
                LIMIT 1
                """
            ).fetchone()
            if it is None:
                raise unittest.SkipTest("No active item found in backup copy")
            cur = conn.execute(
                """
                INSERT INTO stock_batches (
                    item_id, batch_no, expiry, pack_size, mrp,
                    purchase_rate, net_rate, stock_qty, is_recalled, is_quarantined
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
                """,
                (it["item_id"], "FIX4TEST99", "12-2099", "10", 50.0, 35.0, 35.0, 100.0),
            )
            batch_id = int(cur.lastrowid)
            conn.commit()
        finally:
            conn.close()
        cls._batch = {
            "batch_id": batch_id,
            "item_id": int(it["item_id"]),
            "item_name": str(it["item_name"]),
            "batch_no": "FIX4TEST99",
            "expiry": "12-2099",
            "pack_size": "10",
            "mrp": 50.0,
            "stock_qty": 100.0,
        }

    @classmethod
    def tearDownClass(cls):
        if cls._prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = cls._prev_db
        if cls._prev_safe is None:
            os.environ.pop("PHARMACY_TEST_SAFE_DB", None)
        else:
            os.environ["PHARMACY_TEST_SAFE_DB"] = cls._prev_safe
        if cls._prev_prot is None:
            os.environ.pop("PHARMACY_TEST_PROTECTED_DB", None)
        else:
            os.environ["PHARMACY_TEST_PROTECTED_DB"] = cls._prev_prot
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def _count_invoices(self) -> int:
        conn = get_connection()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM sales_invoices").fetchone()[0])
        finally:
            conn.close()

    def _integrity_check(self) -> str:
        conn = get_connection()
        try:
            return str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        finally:
            conn.close()

    def _insert_sample_sale(self, remarks: str) -> int:
        today = date.today().isoformat()
        mrp = float(self._batch["mrp"] or 10.0)
        if mrp <= 0:
            mrp = 10.0
        item = {
            "item_id": self._batch["item_id"],
            "item_name": self._batch["item_name"],
            "stock_batch_id": self._batch["batch_id"],
            "batch_no": self._batch["batch_no"],
            "expiry": self._batch["expiry"],
            "mrp": mrp,
            "sale_qty": 1.0,
            "discount_amount": 0.0,
            "amount": mrp,
            "gst_percent": 0.0,
        }
        return SalesDAO.insert_invoice(
            bill_no="",
            sale_date=today,
            sale_time="10:00 AM",
            sale_type="Cash",
            customer_id=self._customer_id,
            patient_name="WALKIN",
            doctor_id=None,
            discount=0.0,
            paid_amount=mrp,
            total_amount=mrp,
            round_off=0.0,
            net_amount=mrp,
            remarks=remarks,
            items=[item],
            cash_amount=mrp,
            upi_amount=0.0,
            card_amount=0.0,
            credit_amount=0.0,
        )

    def test_cross_process_exclusive_lock_shows_dialog_and_retry_succeeds(self):
        before_count = self._count_invoices()
        holder = _start_exclusive_lock_holder(self._db_path)
        observed: dict[str, object] = {"dialogs": [], "mid_lock_count": None}

        def _handle_modal():
            widget = QApplication.activeModalWidget()
            if isinstance(widget, QMessageBox):
                btn_texts = [b.text() for b in widget.buttons()]
                observed["dialogs"].append((widget.text(), btn_texts))
                # Verify zero half-save while lock is still held.
                conn = sqlite3.connect(self._db_path, timeout=0.05)
                try:
                    # Expected to be locked by holder; count is verified after release before retry.
                    observed["mid_lock_read_locked"] = False
                    conn.execute("SELECT 1").fetchone()
                except sqlite3.OperationalError:
                    observed["mid_lock_read_locked"] = True
                finally:
                    conn.close()
                # Release lock BEFORE clicking Retry.
                _release_lock_holder(holder)
                observed["count_before_retry"] = self._count_invoices()
                for b in widget.buttons():
                    if b.text() == "Retry":
                        b.click()
                        return
            else:
                QTimer.singleShot(50, _handle_modal)

        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(_handle_modal)
        timer.start(100)
        try:
            ok, inv_id = call_with_db_lock_retry(
                None,
                lambda: self._insert_sample_sale("FIX4_RETRY_PROOF"),
                action_label="save sale",
            )
        finally:
            timer.stop()
            _release_lock_holder(holder)

        self.assertEqual(len(observed["dialogs"]), 1)
        dlg_text, dlg_buttons = observed["dialogs"][0]
        self.assertEqual(dlg_text, DB_LOCKED_MESSAGE)
        self.assertIn("Retry", dlg_buttons)
        self.assertIn("Cancel", dlg_buttons)
        self.assertEqual(observed["count_before_retry"], before_count)
        self.assertTrue(ok)
        self.assertIsInstance(inv_id, int)
        self.assertEqual(self._count_invoices(), before_count + 1)
        self.assertEqual(self._integrity_check(), "ok")

    def test_cross_process_exclusive_lock_cancel_aborts_cleanly(self):
        before_count = self._count_invoices()
        holder = _start_exclusive_lock_holder(self._db_path)
        observed: dict[str, object] = {"dialogs": []}

        def _handle_modal():
            widget = QApplication.activeModalWidget()
            if isinstance(widget, QMessageBox):
                observed["dialogs"].append(
                    (widget.text(), [b.text() for b in widget.buttons()])
                )
                for b in widget.buttons():
                    if b.text() == "Cancel":
                        b.click()
                        return
            else:
                QTimer.singleShot(50, _handle_modal)

        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(_handle_modal)
        timer.start(100)
        try:
            ok, result = call_with_db_lock_retry(
                None,
                lambda: self._insert_sample_sale("FIX4_CANCEL_PROOF"),
                action_label="save sale",
            )
        finally:
            timer.stop()
            _release_lock_holder(holder)

        self.assertEqual(len(observed["dialogs"]), 1)
        dlg_text, dlg_buttons = observed["dialogs"][0]
        self.assertEqual(dlg_text, DB_LOCKED_MESSAGE)
        self.assertIn("Retry", dlg_buttons)
        self.assertIn("Cancel", dlg_buttons)
        self.assertFalse(ok)
        self.assertIsNone(result)
        self.assertEqual(self._count_invoices(), before_count)
        self.assertEqual(self._integrity_check(), "ok")

    def test_all_six_screens_wire_db_lock_retry(self):
        screen_files = [
            "screens/counter_sale.py",
            "screens/purchase_invoice.py",
            "screens/credit_note.py",
            "screens/debit_note.py",
            "screens/customer_receipt.py",
            "screens/supplier_payment.py",
        ]
        for rel in screen_files:
            with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("call_with_db_lock_retry", src, f"{rel} missing retry wiring")

    def test_fix3_ui_wiring_counter_sale_and_purchase_invoice(self):
        # Static + runtime checks without mutating data/pharmacy.db.
        from screens.counter_sale import _SalePanel
        from screens.purchase_invoice import _InvoiceDialog

        # Counter Sale _SalePanel: _commit_sale passes expected_version & handles ConcurrentEditError
        with open(os.path.join(REPO_ROOT, "screens/counter_sale.py"), "r", encoding="utf-8") as fh:
            cs_src = fh.read()
        self.assertIn("self._loaded_version = int(inv.get(\"version\") or 1)", cs_src)
        self.assertIn("expected_version", cs_src)
        self.assertIn("CONCURRENT_EDIT_MESSAGE", cs_src)

        # Purchase Invoice _InvoiceDialog: _on_save passes expected_version & handles ConcurrentEditError
        with open(os.path.join(REPO_ROOT, "screens/purchase_invoice.py"), "r", encoding="utf-8") as fh:
            pi_src = fh.read()
        self.assertIn("self._loaded_version = int(inv.get(\"version\") or 1)", pi_src)
        self.assertIn("expected_version", pi_src)
        self.assertIn("CONCURRENT_EDIT_MESSAGE", pi_src)

        # Runtime check of Counter Sale _SalePanel concurrent-edit handling
        panel = _SalePanel()
        try:
            panel._invoice = {"id": 999999, "bill_no": "2026-2027-1", "version": 3}
            panel._loaded_version = 3
            panel._item_rows = []
            panel._commit_locked = False
            captured: dict[str, object] = {}

            def _fake_update_invoice(**kwargs):
                captured.update(kwargs)
                raise _DummyConcurrentEditError(CONCURRENT_EDIT_MESSAGE)

            # Attach signature exposing expected_version so accepts_keyword_arg returns True
            def _sig_stub(
                invoice_id=None, bill_no="", sale_date="", sale_time="", sale_type="",
                customer_id=None, patient_name="", doctor_id=None, discount=0.0,
                paid_amount=0.0, total_amount=0.0, round_off=0.0, net_amount=0.0,
                remarks="", items=None, cn_amount=0.0, dr_amount=0.0,
                settlements=None, cash_amount=0.0, upi_amount=0.0,
                card_amount=0.0, credit_amount=0.0, is_composition=False,
                expected_version=None,
            ):
                return _fake_update_invoice(
                    invoice_id=invoice_id,
                    expected_version=expected_version,
                )

            with (
                mock.patch.object(SalesDAO, "update_invoice", new=staticmethod(_sig_stub)),
                mock.patch.object(panel, "_validate_h1_nrx_requirements", return_value=True),
                mock.patch("screens.counter_sale.QMessageBox.warning") as m_warn,
                mock.patch("screens.counter_sale.QMessageBox.critical") as m_crit,
            ):
                panel._commit_sale()

            self.assertEqual(captured.get("expected_version"), 3)
            self.assertFalse(panel._saved)
            self.assertFalse(panel._commit_locked)
            m_crit.assert_not_called()
            m_warn.assert_called_once()
            self.assertEqual(m_warn.call_args.args[2], CONCURRENT_EDIT_MESSAGE)
        finally:
            panel.deleteLater()

        # Runtime check of Purchase Invoice _InvoiceDialog concurrent-edit handling
        dlg = _InvoiceDialog()
        try:
            dlg._invoice = {"id": 888888, "voucher_no": "P-1", "version": 4}
            dlg._loaded_version = 4
            p_captured: dict[str, object] = {}

            def _fake_pi_update(**kwargs):
                p_captured.update(kwargs)
                raise _DummyConcurrentEditError(CONCURRENT_EDIT_MESSAGE)

            def _pi_sig_stub(
                invoice_id=None, voucher_no="", voucher_date="", voucher_time="",
                purchase_type="", supplier_id=None, invoice_no="", invoice_date="",
                invoice_net_amount=0.0, bill_discount=0.0, due_date="",
                total_amount=0.0, gst_amount=0.0, taxable_amount=0.0,
                cgst_amount=0.0, sgst_amount=0.0, igst_amount=0.0,
                debit_note_amount=0.0, other_amount=0.0, paid_amount=0.0,
                round_off=0.0, net_amount=0.0, remarks="", items=None,
                settlements=None, is_composition=False, expected_version=None,
            ):
                return _fake_pi_update(
                    invoice_id=invoice_id,
                    expected_version=expected_version,
                )

            dlg.voucher_no_edit.setText("P-1")
            dlg._full_voucher_no = "P-1"
            dlg.supplier_combo.addItem("TestSup", 1)
            dlg.supplier_combo.setCurrentIndex(dlg.supplier_combo.count() - 1)
            from types import SimpleNamespace
            dlg._item_rows = [
                SimpleNamespace(
                    item_id=1,
                    item_name="TestMed",
                    batch_no="B1",
                    expiry="12-2099",
                    pay_qty=1.0,
                    free_qty=0.0,
                    rate=100.0,
                    mrp=100.0,
                    discount=0.0,
                    gst_percent=0.0,
                    taxable_amount=100.0,
                    gst_amount=0.0,
                    cgst_amount=0.0,
                    sgst_amount=0.0,
                    igst_amount=0.0,
                    to_dict=lambda: {"item_id": 1},
                )
            ]

            with (
                mock.patch.object(PurchaseDAO, "update_invoice", new=staticmethod(_pi_sig_stub)),
                mock.patch("screens.purchase_invoice.confirm_transaction_date", return_value=True),
                mock.patch("database.date_lock.validate_transaction_date", return_value=None),
                mock.patch.object(dlg, "_compute_effective_lines_and_totals", return_value=([], 100.0, 100.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
                mock.patch("screens.purchase_invoice.QMessageBox.warning") as m_warn,
                mock.patch("screens.purchase_invoice.QMessageBox.critical") as m_crit,
                mock.patch.object(dlg, "accept") as m_accept,
            ):
                dlg._on_save()

            self.assertEqual(p_captured.get("expected_version"), 4)
            self.assertFalse(dlg.was_saved)
            m_accept.assert_not_called()
            m_crit.assert_not_called()
            m_warn.assert_called_once()
            self.assertEqual(m_warn.call_args.args[2], CONCURRENT_EDIT_MESSAGE)
        finally:
            dlg.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
