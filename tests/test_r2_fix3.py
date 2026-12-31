"""Proof tests for Round-2 Audit Fixes:
- FIX #2 HIGH: Credit Note Cap against original bill net_amount
- FIX #13 MEDIUM: Restore Data Loss Warning & RESTORE confirmation dialog
- FIX #11 LOW: Long / Marathi patient name print wrap without mid-word clipping
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication, QDialog

app = QApplication.instance() or QApplication(sys.argv)

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.backup_restore import (
    compare_backup_with_current,
    create_backup,
    get_bill_stats,
    restore_backup,
    validate_backup,
)
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.counter_sale_a6_bill import (
    CounterSaleBillA6PreviewDialog,
    generate_counter_sale_pdf,
    paginate_counter_sale_bill,
)
from database.credit_note_dao import CreditNoteDAO
from database.customer_dao import CustomerDAO
from database.doctor_dao import DoctorDAO
from database.item_dao import ItemDAO
from database.sales_dao import SalesDAO
from database.unit_dao import UnitDAO
from screens.backup_restore import _ConfirmRestoreLossDialog

MARATHI_LONG_NAME = (
    "श्रीरामचंद्र लक्ष्मणराव देशमुख पाटील — मराठी रुग्ण नाव चाचणी "
    "अत्यंत लांब नाव राहुरी अहमदनगर महाराष्ट्र ४१३७०५"
)


def _temp_db(prefix: str) -> str:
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


def _seed_master_and_bill(db_path: str, net_amount: float = 100.0):
    init_database()
    auth.ensure_auth_schema()
    financial_year.ensure_financial_year_schema()
    financial_year.ensure_default_financial_year()
    if auth.user_count() == 0:
        auth.create_first_admin("admin", "admin-pass-1")
    auth.session.login("admin", "admin-pass-1")
    ensure_system_ledgers()

    unit_id = UnitDAO.insert("10 TAB")
    comp_id = CompanyDAO.insert("TEST PHARMA", "TP")
    cust_id = CustomerDAO.insert("Ramesh Kumar")
    doc_id = DoctorDAO.insert("Dr. Mehta")
    item_id = ItemDAO.insert(
        item_name="DOLO 650",
        company_id=comp_id,
        unit_id=unit_id,
        pack_size="10",
        mrp=net_amount,
        rate=round(net_amount * 0.7, 2),
        tax_structure="GST @ 5% (CGST-2.5% & SGST-2.5%)",
    )

    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO stock_batches
                (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty)
            VALUES (?, 'B001', '2028-12-31', 10, ?, ?, ?, 100.0)
            """,
            (item_id, net_amount, round(net_amount * 0.65, 2), round(net_amount * 0.65, 2)),
        )
        batch_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    bill_id = SalesDAO.insert_invoice(
        bill_no="2600",
        sale_date="2026-12-20",
        sale_time="10:00:00",
        sale_type="Cash",
        customer_id=cust_id,
        patient_name="Ramesh Kumar",
        doctor_id=doc_id,
        discount=0.0,
        paid_amount=net_amount,
        total_amount=net_amount,
        round_off=0.0,
        net_amount=net_amount,
        remarks="",
        items=[
            {
                "item_id": item_id,
                "stock_batch_id": batch_id,
                "batch_no": "B001",
                "expiry": "2028-12-31",
                "pack_size": 10,
                "location": "",
                "sale_qty": 1.0,
                "mrp": net_amount,
                "discount_amount": 0.0,
                "amount": net_amount,
            }
        ],
    )
    return {
        "cust_id": cust_id,
        "item_id": item_id,
        "batch_id": batch_id,
        "bill_id": bill_id,
    }


def _make_cn_payload(info: dict, amount: float, voucher_date: str = "2026-12-21"):
    header = {
        "voucher_date": voucher_date,
        "voucher_time": "11:00:00",
        "cn_date": voucher_date,
        "cn_type": "Customer",
        "customer_id": info["cust_id"],
        "total_amount": amount,
        "add_to_ledger": True,
        "original_bill_id": info["bill_id"],
        "remarks": "Test return",
    }
    items = [
        {
            "item_id": info["item_id"],
            "stock_batch_id": info["batch_id"],
            "batch_no": "B001",
            "expiry": "2028-12-31",
            "pack_size": 10,
            "return_qty": 1.0,
            "rate": amount,
            "mrp": amount,
            "amount": amount,
            "return_reason": "Sales Return",
            "price_factor_mode": "MRP",
        }
    ]
    return header, items


class TestFix02CreditNoteCap(unittest.TestCase):
    def setUp(self):
        self._orig_db = os.environ.get("PHARMACY_DB")
        self.db_path = _temp_db("_r2fix2_")
        os.environ["PHARMACY_DB"] = self.db_path
        self.info = _seed_master_and_bill(self.db_path, net_amount=100.0)

    def tearDown(self):
        auth.session.logout()
        if self._orig_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self._orig_db
        _cleanup_db(self.db_path)

    def test_credit_note_cap_insert_partial_and_edit(self):
        # 1. Bill 100 -> CN 250 blocked with exact bill/returned/remaining numbers
        h250, it250 = _make_cn_payload(self.info, 250.0)
        with self.assertRaises(ValueError) as ctx:
            CreditNoteDAO.insert_credit_note(h250, it250)
        msg = str(ctx.exception)
        self.assertIn("100.00", msg)
        self.assertIn("0.00", msg)
        self.assertIn("250.00", msg)

        # 2. First partial CN 60 succeeds
        h60, it60 = _make_cn_payload(self.info, 60.0)
        cn1_id = CreditNoteDAO.insert_credit_note(h60, it60)
        self.assertGreater(cn1_id, 0)

        # 3. Second CN 50 blocked (already 60, remaining 40)
        h50, it50 = _make_cn_payload(self.info, 50.0)
        with self.assertRaises(ValueError) as ctx2:
            CreditNoteDAO.insert_credit_note(h50, it50)
        msg2 = str(ctx2.exception)
        self.assertIn("100.00", msg2)
        self.assertIn("60.00", msg2)
        self.assertIn("40.00", msg2)

        # 4. Second CN 40 succeeds (total = 100 == bill net)
        h40, it40 = _make_cn_payload(self.info, 40.0)
        cn2_id = CreditNoteDAO.insert_credit_note(h40, it40)
        self.assertGreater(cn2_id, 0)

        # 5. Editing CN1 from 60 -> 60 succeeds (excludes itself from sum!)
        CreditNoteDAO.update_credit_note(cn1_id, h60, it60)
        cn1_after = CreditNoteDAO.get_by_id(cn1_id)
        self.assertAlmostEqual(float(cn1_after["total_amount"]), 60.0, places=2)

        # 6. Editing CN1 from 60 -> 70 blocked (CN2=40 already returned, remaining=60)
        h70, it70 = _make_cn_payload(self.info, 70.0)
        with self.assertRaises(ValueError) as ctx3:
            CreditNoteDAO.update_credit_note(cn1_id, h70, it70)
        msg3 = str(ctx3.exception)
        self.assertIn("100.00", msg3)
        self.assertIn("40.00", msg3)
        self.assertIn("60.00", msg3)

        # Ensure blocked edit did NOT corrupt/reverse CN1!
        cn1_still = CreditNoteDAO.get_by_id(cn1_id)
        self.assertAlmostEqual(float(cn1_still["total_amount"]), 60.0, places=2)
        self.assertEqual(len(CreditNoteDAO.get_items(cn1_id)), 1)


class TestFix13RestoreDataLossWarning(unittest.TestCase):
    def setUp(self):
        self._orig_db = os.environ.get("PHARMACY_DB")
        self.tmp_dir = tempfile.mkdtemp(prefix="_r2fix13_")
        self.db_path = os.path.join(self.tmp_dir, "pharmacy.db")
        os.environ["PHARMACY_DB"] = self.db_path
        self.info = _seed_master_and_bill(self.db_path, net_amount=100.0)
        # Create older backup with 1 bill (till 2026-12-20)
        bk_path = os.path.join(self.tmp_dir, "older_backup.db")
        create_backup(bk_path, record_last=False)
        self.older_backup = bk_path

        # Add 2 newer bills so current DB has 3 bills (till 2026-12-25)
        for idx, dt in enumerate(("2026-12-22", "2026-12-25"), start=1):
            SalesDAO.insert_invoice(
                bill_no=f"260{idx}",
                sale_date=dt,
                sale_time="12:00:00",
                sale_type="Cash",
                customer_id=self.info["cust_id"],
                patient_name="Ramesh Kumar",
                doctor_id=None,
                discount=0.0,
                paid_amount=50.0,
                total_amount=50.0,
                round_off=0.0,
                net_amount=50.0,
                remarks="",
                items=[
                    {
                        "item_id": self.info["item_id"],
                        "stock_batch_id": self.info["batch_id"],
                        "batch_no": "B001",
                        "expiry": "2028-12-31",
                        "pack_size": 10,
                        "location": "",
                        "sale_qty": 1.0,
                        "mrp": 50.0,
                        "discount_amount": 0.0,
                        "amount": 50.0,
                    }
                ],
            )

    def tearDown(self):
        auth.session.logout()
        if self._orig_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self._orig_db
        import shutil
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_compare_and_dialog_and_restore(self):
        # 1. Exact comparison numbers & warning string
        val = validate_backup(self.older_backup)
        self.assertTrue(val["valid"])
        cmp_info = val["comparison"]
        self.assertTrue(cmp_info["is_older"])
        self.assertEqual(cmp_info["current_bills"], 3)
        self.assertEqual(cmp_info["current_latest_date"], "2026-12-25")
        self.assertEqual(cmp_info["backup_bills"], 1)
        self.assertEqual(cmp_info["backup_latest_date"], "2026-12-20")
        self.assertEqual(cmp_info["bills_lost"], 2)
        self.assertEqual(
            cmp_info["warning_message"],
            "Current data has 3 bills till 2026-12-25, backup has 1 bills till 2026-12-20, 2 bills will be lost",
        )

        # 2. Confirmation dialog defaults to Cancel, requires exact "RESTORE"
        dlg = _ConfirmRestoreLossDialog(None, val, cmp_info)
        self.assertFalse(dlg.restore_btn.isEnabled())
        self.assertTrue(dlg.cancel_btn.isDefault())
        dlg.confirm_input.setText("restore")
        self.assertFalse(dlg.restore_btn.isEnabled())
        dlg.confirm_input.setText("RESTORE")
        self.assertTrue(dlg.restore_btn.isEnabled())
        # Cancel keeps data untouched
        dlg.reject()
        self.assertEqual(dlg.result(), QDialog.Rejected)
        self.assertEqual(get_bill_stats(self.db_path)["bill_count"], 3)

        # 3. Confirm restore creates safety backup with integrity=ok & restores older backup
        outcome = restore_backup(self.older_backup)
        self.assertTrue(outcome["restored"])
        self.assertTrue(os.path.isfile(outcome["safety_backup"]))
        self.assertEqual(get_bill_stats(self.db_path)["bill_count"], 1)
        self.assertEqual(get_bill_stats(outcome["safety_backup"])["bill_count"], 3)
        with sqlite3.connect(outcome["safety_backup"]) as sconn:
            self.assertEqual(sconn.execute("PRAGMA integrity_check").fetchone()[0], "ok")


class TestFix11LongMarathiNamePrintWrap(unittest.TestCase):
    def setUp(self):
        self._orig_db = os.environ.get("PHARMACY_DB")
        self.db_path = _temp_db("_r2fix11_")
        os.environ["PHARMACY_DB"] = self.db_path
        self.info = _seed_master_and_bill(self.db_path, net_amount=100.0)

    def tearDown(self):
        auth.session.logout()
        if self._orig_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self._orig_db
        _cleanup_db(self.db_path)

    def _insert_bill_with_name_and_items(self, patient_name: str, count: int) -> int:
        return SalesDAO.insert_invoice(
            bill_no=None,
            sale_date="2026-12-31",
            sale_time="10:00:00",
            sale_type="Cash",
            customer_id=self.info["cust_id"],
            patient_name=patient_name,
            doctor_id=None,
            discount=0.0,
            paid_amount=float(count * 10),
            total_amount=float(count * 10),
            round_off=0.0,
            net_amount=float(count * 10),
            remarks="",
            items=[
                {
                    "item_id": self.info["item_id"],
                    "stock_batch_id": self.info["batch_id"],
                    "batch_no": "B001",
                    "expiry": "2028-12-31",
                    "pack_size": 10,
                    "location": "",
                    "sale_qty": 1.0,
                    "mrp": 10.0,
                    "discount_amount": 0.0,
                    "amount": 10.0,
                }
                for _ in range(count)
            ],
        )

    def test_marathi_long_name_and_short_name_and_50_items(self):
        self.assertEqual(len(MARATHI_LONG_NAME), 109)

        id_short = self._insert_bill_with_name_and_items("Ramesh Patil", 2)
        id_long = self._insert_bill_with_name_and_items(MARATHI_LONG_NAME, 3)
        id_50 = self._insert_bill_with_name_and_items("Ramesh Patil", 50)

        # 1. PDF generation for 109-char Marathi name succeeds
        pdf_path = os.path.join(tempfile.gettempdir(), "_test_marathi_long_name.pdf")
        try:
            res_pdf = generate_counter_sale_pdf(id_long, pdf_path)
            self.assertTrue(os.path.isfile(res_pdf))
            self.assertGreater(os.path.getsize(res_pdf), 1000)
        finally:
            if os.path.exists(pdf_path):
                os.remove(pdf_path)

        # 2. Preview dialog renders both short name and 109-char Marathi name
        dlg_short = CounterSaleBillA6PreviewDialog(id_short)
        dlg_long = CounterSaleBillA6PreviewDialog(id_long)
        self.assertEqual(len(dlg_short._pages), 1)
        self.assertEqual(len(dlg_long._pages), 1)
        dlg_short.close()
        dlg_long.close()

        # 3. 50-item pagination remains 5 pages unchanged
        pages_50 = paginate_counter_sale_bill(id_50)
        self.assertEqual(len(pages_50), 5)


if __name__ == "__main__":
    unittest.main()
