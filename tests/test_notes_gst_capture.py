"""Tests for Credit Note and Debit Note GST capture, UI warnings, accounting, and printing."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication, QMessageBox

app = QApplication.instance() or QApplication(sys.argv)

from database import auth, financial_year
from database import document_printing as printing
from database.account_roles import (
    ROLE_INPUT_CGST,
    ROLE_INPUT_IGST,
    ROLE_INPUT_SGST,
    ROLE_OUTPUT_CGST,
    ROLE_OUTPUT_IGST,
    ROLE_OUTPUT_SGST,
    ROLE_PURCHASE_RETURN,
    ROLE_SALES_RETURN,
    ensure_system_ledgers,
)
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import CreditNoteDAO
from database.customer_dao import CustomerDAO
from database.debit_note_dao import DebitNoteDAO
from database.item_dao import ItemDAO
from database.ledger_dao import LedgerDAO
from database.settings_dao import SettingsDAO
from database.supplier_dao import SupplierDAO
from database.trial_balance_dao import TrialBalanceDAO
from database.unit_dao import UnitDAO
from screens.credit_note import _CreditNoteEntryDialog
from screens.debit_note import _DebitNoteEntryDialog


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


class TestNotesGSTCapture(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("test_notes_gst_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        init_database()
        ensure_system_ledgers()
        auth.ensure_auth_schema()
        financial_year.ensure_default_financial_year()
        SettingsDAO.save_shop_profile(
            shop_name="SHREE SAMARTH MEDICAL AND GEN STORE",
            shop_gstin="27AABCU9603R1ZM",
            shop_state="MAHARASHTRA",
            shop_state_code="27",
        )

        self.company_id = CompanyDAO.insert("Test Pharma", "TP")
        self.unit_id = UnitDAO.insert("Strip")

        self.item_dolo = ItemDAO.insert(
            item_name="DOLO 650",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="5",
            rate=20.0,
            mrp=30.0,
        )
        self.item_calpol = ItemDAO.insert(
            item_name="CALPOL 500",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="10",
            tax_structure="GST @ 12% (CGST-6% & SGST-6%)",
            rate=100.0,
            mrp=140.0,
        )
        self.item_notax = ItemDAO.insert(
            item_name="HERBAL TONIC",
            unit_id=self.unit_id,
            company_id=self.company_id,
            pack_size="1",
            tax_structure="",
            rate=50.0,
            mrp=70.0,
        )

        conn = get_connection()
        try:
            self.batch_dolo = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'DOLO-B1', '12/28', '10', 30.0, 20.0, 20.0, 200.0)",
                (self.item_dolo,),
            ).lastrowid
            self.batch_calpol = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'CAL-B1', '12/28', '10', 140.0, 100.0, 100.0, 200.0)",
                (self.item_calpol,),
            ).lastrowid
            self.batch_notax = conn.execute(
                "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
                "VALUES (?, 'HERB-B1', '12/28', '1', 70.0, 50.0, 50.0, 200.0)",
                (self.item_notax,),
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

        self.cust_mh = CustomerDAO.insert(
            "MH RETAIL",
            state="MAHARASHTRA",
            gstin="27WXYZP1234Q1Z9",
        )
        self.cust_gj = CustomerDAO.insert(
            "GJ CLINIC",
            state="GUJARAT",
            gstin="24WXYZP1234Q1Z2",
        )
        self.sup_mh = SupplierDAO.insert(
            "MH PHARMA DIST",
            state="MAHARASHTRA",
            gstin="27ABCDE1234F1Z5",
        )
        self.sup_gj = SupplierDAO.insert(
            "GJ WHOLESALE",
            state="GUJARAT",
            gstin="24ABCDE1234F1Z8",
        )
        self.tmp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp_dir.cleanup()
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    def _role_id(self, role: str) -> int:
        return int(LedgerDAO.get_by_system_role(role)["id"])

    def _ledger_nets(self, ref_type: str, ref_id: int) -> dict[int, float]:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT ledger_id, SUM(debit) - SUM(credit) AS net "
                "FROM ledger_transactions "
                "WHERE reference_type = ? AND reference_id = ? "
                "GROUP BY ledger_id HAVING ABS(SUM(debit) - SUM(credit)) > 0.001",
                (ref_type, ref_id),
            ).fetchall()
            return {int(r["ledger_id"]): round(float(r["net"]), 2) for r in rows}
        finally:
            conn.close()

    def test_01_credit_note_intra_and_inter_gst_edit_delete_and_tb(self):
        # Dolo 650 qty 5 MRP 30/10 = 15.00 @ 5% GST -> taxable 14.29, gst 0.71, CGST 0.36, SGST 0.35
        cn_id = CreditNoteDAO.insert_credit_note(
            {
                "voucher_date": "2026-04-15",
                "cn_date": "2026-04-15",
                "cn_type": "Customer",
                "customer_id": self.cust_mh,
                "total_amount": 15.00,
                "add_to_ledger": True,
                "remarks": "Intra return",
            },
            [{
                "item_id": self.item_dolo,
                "stock_batch_id": self.batch_dolo,
                "batch_no": "DOLO-B1",
                "expiry": "12/28",
                "pack_size": "10",
                "rate": 20.0,
                "mrp": 30.0,
                "return_qty": 5.0,
                "less_amount": 0.0,
                "amount": 15.00,
                "return_reason": "Sales Return",
                "price_factor": 1.0,
            }],
        )
        cn = CreditNoteDAO.get_by_id(cn_id)
        self.assertEqual(cn["taxable_amount"], 14.29)
        self.assertEqual(cn["cgst_amount"], 0.36)
        self.assertEqual(cn["sgst_amount"], 0.35)
        self.assertEqual(cn["igst_amount"], 0.0)
        self.assertEqual(cn["total_gst_amount"], 0.71)

        items = CreditNoteDAO.get_items(cn_id)
        self.assertEqual(items[0]["gst_percent"], 5.0)
        self.assertEqual(items[0]["taxable_amount"], 14.29)
        self.assertEqual(items[0]["cgst_amount"], 0.36)
        self.assertEqual(items[0]["sgst_amount"], 0.35)

        nets = self._ledger_nets("CREDIT_NOTE", cn_id)
        self.assertEqual(nets[self._role_id(ROLE_SALES_RETURN)], 14.29)
        self.assertEqual(nets[self._role_id(ROLE_OUTPUT_CGST)], 0.36)
        self.assertEqual(nets[self._role_id(ROLE_OUTPUT_SGST)], 0.35)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # Edit Credit Note to inter-state customer (GJ) qty 10 -> Rs 30.00 @ 5%:
        # taxable = 30 / 1.05 = 28.57, gst = 1.43 IGST
        CreditNoteDAO.update_credit_note(
            cn_id,
            {
                "voucher_date": "2026-04-15",
                "cn_date": "2026-04-15",
                "cn_type": "Customer",
                "customer_id": self.cust_gj,
                "total_amount": 30.00,
                "add_to_ledger": True,
                "remarks": "Inter return edited",
            },
            [{
                "item_id": self.item_dolo,
                "stock_batch_id": self.batch_dolo,
                "batch_no": "DOLO-B1",
                "expiry": "12/28",
                "pack_size": "10",
                "rate": 20.0,
                "mrp": 30.0,
                "return_qty": 10.0,
                "less_amount": 0.0,
                "amount": 30.00,
                "return_reason": "Sales Return",
                "price_factor": 1.0,
            }],
        )
        cn_upd = CreditNoteDAO.get_by_id(cn_id)
        self.assertEqual(cn_upd["taxable_amount"], 28.57)
        self.assertEqual(cn_upd["cgst_amount"], 0.0)
        self.assertEqual(cn_upd["sgst_amount"], 0.0)
        self.assertEqual(cn_upd["igst_amount"], 1.43)
        self.assertEqual(cn_upd["total_gst_amount"], 1.43)

        nets_upd = self._ledger_nets("CREDIT_NOTE", cn_id)
        self.assertEqual(nets_upd[self._role_id(ROLE_SALES_RETURN)], 28.57)
        self.assertEqual(nets_upd[self._role_id(ROLE_OUTPUT_IGST)], 1.43)
        self.assertNotIn(self._role_id(ROLE_OUTPUT_CGST), nets_upd)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # Print check includes Shop GSTIN, Party GSTIN, Taxable, IGST
        pdf_path = Path(self.tmp_dir.name) / "cn_gst.pdf"
        printing.generate_credit_note(cn_id, pdf_path)
        pdf_bytes = pdf_path.read_bytes()
        self.assertIn(b"27AABCU9603R1ZM", pdf_bytes)
        self.assertIn(b"24WXYZP1234Q1Z2", pdf_bytes)
        self.assertIn(b"28.57", pdf_bytes)
        self.assertIn(b"1.43", pdf_bytes)

        # Delete Credit Note -> reverses GST entries completely & stays balanced
        CreditNoteDAO.delete_credit_note(cn_id)
        self.assertIsNone(CreditNoteDAO.get_by_id(cn_id))
        self.assertEqual(self._ledger_nets("CREDIT_NOTE", cn_id), {})
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    def test_02_debit_note_intra_and_inter_gst_edit_delete_and_tb(self):
        # Return 1 pack Calpol @ 112.00 inclusive 12% GST -> taxable 100.00, CGST 6.00, SGST 6.00
        dn_id = DebitNoteDAO.insert_credit_note if False else DebitNoteDAO.insert_debit_note(
            {
                "voucher_date": "2026-04-16",
                "dn_date": "2026-04-16",
                "dn_type": "Supplier",
                "supplier_id": self.sup_mh,
                "total_amount": 112.00,
                "add_to_ledger": True,
                "remarks": "Intra supplier return",
            },
            [{
                "item_id": self.item_calpol,
                "stock_batch_id": self.batch_calpol,
                "batch_no": "CAL-B1",
                "expiry": "12/28",
                "pack_size": "10",
                "rate": 112.0,
                "mrp": 140.0,
                "return_qty": 1.0,
                "free_qty": 0.0,
                "is_pack_qty": True,
                "less_amount": 0.0,
                "amount": 112.00,
                "return_reason": "Purchase Return",
                "price_factor": 1.0,
            }],
        )
        dn = DebitNoteDAO.get_by_id(dn_id)
        self.assertEqual(dn["taxable_amount"], 100.00)
        self.assertEqual(dn["cgst_amount"], 6.00)
        self.assertEqual(dn["sgst_amount"], 6.00)
        self.assertEqual(dn["igst_amount"], 0.0)
        self.assertEqual(dn["total_gst_amount"], 12.00)

        dn_items = DebitNoteDAO.get_items(dn_id)
        self.assertEqual(dn_items[0]["gst_percent"], 12.0)
        self.assertEqual(dn_items[0]["taxable_amount"], 100.00)

        nets = self._ledger_nets("DEBIT_NOTE", dn_id)
        self.assertEqual(nets[self._role_id(ROLE_PURCHASE_RETURN)], -100.00)
        self.assertEqual(nets[self._role_id(ROLE_INPUT_CGST)], -6.00)
        self.assertEqual(nets[self._role_id(ROLE_INPUT_SGST)], -6.00)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # Edit to inter-state supplier (GJ) + header less discount 10.00 => 224 - 10 = 214.00
        # orig GST on 224 @ 12% = 24.00 -> scaled = 24 * 214 / 224 = 22.93 IGST, taxable = 191.07
        DebitNoteDAO.update_debit_note(
            dn_id,
            {
                "voucher_date": "2026-04-16",
                "dn_date": "2026-04-16",
                "dn_type": "Supplier",
                "supplier_id": self.sup_gj,
                "discount_pct": 0.0,
                "less_amount": 10.00,
                "total_amount": 214.00,
                "add_to_ledger": True,
                "remarks": "Inter return w/ less",
            },
            [{
                "item_id": self.item_calpol,
                "stock_batch_id": self.batch_calpol,
                "batch_no": "CAL-B1",
                "expiry": "12/28",
                "pack_size": "10",
                "rate": 112.0,
                "mrp": 140.0,
                "return_qty": 2.0,
                "free_qty": 0.0,
                "is_pack_qty": True,
                "less_amount": 0.0,
                "amount": 224.00,
                "return_reason": "Purchase Return",
                "price_factor": 1.0,
            }],
        )
        dn_upd = DebitNoteDAO.get_by_id(dn_id)
        self.assertEqual(dn_upd["taxable_amount"], 191.07)
        self.assertEqual(dn_upd["cgst_amount"], 0.0)
        self.assertEqual(dn_upd["sgst_amount"], 0.0)
        self.assertEqual(dn_upd["igst_amount"], 22.93)
        self.assertEqual(dn_upd["total_gst_amount"], 22.93)

        nets_upd = self._ledger_nets("DEBIT_NOTE", dn_id)
        self.assertEqual(nets_upd[self._role_id(ROLE_PURCHASE_RETURN)], -191.07)
        self.assertEqual(nets_upd[self._role_id(ROLE_INPUT_IGST)], -22.93)
        self.assertTrue(TrialBalanceDAO.verify_balanced())

        # Print includes GST breakup
        pdf_path = Path(self.tmp_dir.name) / "dn_gst.pdf"
        printing.generate_debit_note(dn_id, pdf_path)
        pdf_bytes = pdf_path.read_bytes()
        self.assertIn(b"24ABCDE1234F1Z8", pdf_bytes)
        self.assertIn(b"191.07", pdf_bytes)
        self.assertIn(b"22.93", pdf_bytes)

        # Delete restores stock + reverses GST ledger rows
        DebitNoteDAO.delete_debit_note(dn_id)
        self.assertEqual(self._ledger_nets("DEBIT_NOTE", dn_id), {})
        self.assertTrue(TrialBalanceDAO.verify_balanced())

    def test_03_dialogs_show_tax_warning_and_save_gst_live(self):
        # 1. Credit Note Dialog
        cn_dlg = _CreditNoteEntryDialog()
        self.addCleanup(cn_dlg.deleteLater)
        cn_dlg.show()
        app.processEvents()

        cn_dlg.customer_combo.set_selected_id(self.cust_mh)
        cn_dlg._entry_bar.item_combo.set_selected_id(self.item_notax)
        app.processEvents()
        cn_dlg._entry_bar.qty_edit.setText("2")
        with mock.patch.object(QMessageBox, "warning"):
            cn_dlg._on_add_item()
        app.processEvents()

        self.assertIn("Tax not set for HERBAL TONIC", cn_dlg._tax_warning_label.text())
        self.assertEqual(cn_dlg._item_rows[0].gst_percent, 0.0)
        self.assertIn("Total GST: 0.00", cn_dlg._gst_summary_label.text())

        # Add Dolo 650 (5% GST) qty 5 = 15.00
        cn_dlg._entry_bar.item_combo.set_selected_id(self.item_dolo)
        app.processEvents()
        cn_dlg._entry_bar.qty_edit.setText("5")
        cn_dlg._entry_bar.price_factor_combo.setCurrentText("MRP")
        with mock.patch.object(QMessageBox, "warning"):
            cn_dlg._on_add_item()
        app.processEvents()

        self.assertIn("Tax not set for HERBAL TONIC", cn_dlg._tax_warning_label.text())
        self.assertNotIn("DOLO 650", cn_dlg._tax_warning_label.text())
        self.assertIn("CGST: 0.36", cn_dlg._gst_summary_label.text())
        self.assertIn("SGST: 0.35", cn_dlg._gst_summary_label.text())

        # Switch customer to Gujarat -> switches live to IGST
        cn_dlg.customer_combo.set_selected_id(self.cust_gj)
        app.processEvents()
        self.assertIn("IGST: 0.71", cn_dlg._gst_summary_label.text())
        cn_dlg.close()

        # 2. Debit Note Dialog
        dn_dlg = _DebitNoteEntryDialog()
        self.addCleanup(dn_dlg.deleteLater)
        dn_dlg.show()
        app.processEvents()

        dn_dlg.supplier_combo.set_selected_id(self.sup_mh)
        dn_dlg._entry_bar.item_combo.set_selected_id(self.item_notax)
        app.processEvents()
        dn_dlg._entry_bar.qty_edit.setText("1")
        with mock.patch.object(QMessageBox, "warning"):
            dn_dlg._on_add_item()
        app.processEvents()

        self.assertIn("Tax not set for HERBAL TONIC", dn_dlg._tax_warning_label.text())
        self.assertEqual(dn_dlg._item_rows[0].gst_percent, 0.0)

        # Add Calpol 1 pack @ 112.00 rate
        dn_dlg._entry_bar.item_combo.set_selected_id(self.item_calpol)
        app.processEvents()
        dn_dlg._entry_bar.rate_edit.setText("112.00")
        dn_dlg._entry_bar.qty_edit.setText("1")
        with mock.patch.object(QMessageBox, "warning"):
            dn_dlg._on_add_item()
        app.processEvents()

        self.assertIn("CGST: 6.00", dn_dlg._gst_summary_label.text())
        self.assertIn("SGST: 6.00", dn_dlg._gst_summary_label.text())

        # Switch supplier to Gujarat -> IGST
        dn_dlg.supplier_combo.set_selected_id(self.sup_gj)
        app.processEvents()
        self.assertIn("IGST: 12.00", dn_dlg._gst_summary_label.text())
        dn_dlg.close()

    def test_04_legacy_note_without_gst_columns_prints_cleanly(self):
        # Simulate pre-upgrade legacy CN/DN row with NULL taxable_amount
        conn = get_connection()
        try:
            cn_id = conn.execute(
                """
                INSERT INTO credit_notes (voucher_no, voucher_date, voucher_time, cn_date, cn_type, customer_id, total_amount, ledger_amount, remarks)
                VALUES ('CN-OLD-1', '2025-10-01', '10:00 AM', '2025-10-01', 'Customer', ?, 50.0, 50.0, 'Old CN')
                """,
                (self.cust_mh,),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO credit_note_items (credit_note_id, item_id, stock_batch_id, batch_no, expiry, pack_size, rate, mrp, return_qty, less_amount, amount, return_reason, price_factor)
                VALUES (?, ?, ?, 'DOLO-B1', '12/28', '10', 20.0, 30.0, 5.0, 0.0, 50.0, 'Sales Return', 1.0)
                """,
                (cn_id, self.item_dolo, self.batch_dolo),
            )
            conn.commit()
        finally:
            conn.close()

        lines = printing._document_lines("Credit Note", CreditNoteDAO.get_by_id(cn_id), CreditNoteDAO.get_items(cn_id))
        joined = "\n".join(lines)
        self.assertIn("50.00", joined)
        self.assertNotIn("CGST Amount", joined)


if __name__ == "__main__":
    unittest.main(verbosity=2)
